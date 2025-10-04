#!/usr/bin/env python3
"""
DICOM-RT Storage Receiver Service

Implements a Storage SCP using pynetdicom that accepts all storage SOP classes,
with a focus on DICOM-RT (RTPLAN, RTSTRUCT, RTDOSE, etc.).

Features:
- Configurable AE Title, bind address, port, storage directory
- Accepts all transfer syntaxes
- Concurrent connections (threaded server)
- Timestamped logging; flat storage with short filenames
- Optional Verification (C-ECHO)

Usage: python app.py --help
"""
from __future__ import annotations

import argparse
import os
import sys
import signal
import time
from datetime import datetime
from pathlib import Path
from typing import Optional, Tuple
import socket
import uuid

import yaml
from pydicom.dataset import Dataset
from pydicom.filewriter import write_file_meta_info
from pydicom.uid import ExplicitVRLittleEndian, ImplicitVRLittleEndian

from pynetdicom import (
    AE,
    evt,
    ALL_TRANSFER_SYNTAXES,
    AllStoragePresentationContexts,
    debug_logger,
)
from pynetdicom import build_context


def load_config(path: Optional[str]) -> dict:
    if not path:
        return {}
    with open(path, "r", encoding="utf-8") as f:
        return yaml.safe_load(f) or {}


def ensure_dir(p: Path) -> None:
    p.mkdir(parents=True, exist_ok=True)


def _modality_prefix(ds) -> str:
    """Map modality/SOP class into a short file prefix.

    Examples:
    - CT -> CT
    - RTPLAN -> RP
    - RTSTRUCT -> RS
    - RTDOSE -> RD
    - RTIMAGE -> RI
    Fallback: first two letters of modality or 'DC'.
    """
    mod = str(getattr(ds, "Modality", "")).upper()
    if not mod:
        sop_class = str(getattr(ds, "SOPClassUID", ""))
        if sop_class.endswith(".66.1"):
            mod = "RTSTRUCT"
        elif sop_class.endswith(".66.2"):
            mod = "RTPLAN"
        elif sop_class.endswith(".66.3"):
            mod = "RTDOSE"
        elif sop_class.endswith(".66.4"):
            mod = "RTIMAGE"

    mapping = {
        "RTPLAN": "RP",
        "RTSTRUCT": "RS",
        "RTDOSE": "RD",
        "RTIMAGE": "RI",
    }
    if mod in mapping:
        return mapping[mod]
    if mod:
        return mod[:2]
    return "DC"


def _is_pesel(value: str) -> bool:
    s = ''.join(ch for ch in str(value) if ch.isdigit())
    if len(s) != 11:
        return False
    try:
        digits = [int(c) for c in s]
    except ValueError:
        return False
    weights = [1, 3, 7, 9, 1, 3, 7, 9, 1, 3]
    total = sum(digits[i] * weights[i] for i in range(10))
    check = (10 - (total % 10)) % 10
    return digits[10] == check


def _patient_key(ds) -> str:
    """Return preferred patient folder name: PESEL if available, else PatientID, else UNKNOWN.

    Heuristics:
    - If PatientID is an 11-digit PESEL and passes checksum, use it.
    - Else, if OtherPatientIDs contains an 11-digit PESEL, use that.
    - Else, if OtherPatientIDsSequence items contain PatientID that is valid PESEL, use that.
    - Else, use PatientID (sanitized) if present.
    - Else, "UNKNOWN".
    """
    # 1) PatientID direct
    pid = getattr(ds, 'PatientID', None)
    if pid and _is_pesel(str(pid)):
        key = str(pid)
    else:
        key = None

    # 2) OtherPatientIDs (0010,1000) as string with possible tokens
    if not key:
        opids = getattr(ds, 'OtherPatientIDs', None)
        if opids:
            # Look for 11-digit sequences
            tokens = [tok for tok in str(opids).replace('\\', ' ').replace('/', ' ').split()]
            for tok in tokens:
                if _is_pesel(tok):
                    key = tok
                    break

    # 3) OtherPatientIDsSequence (0010,1002)
    if not key:
        seq = getattr(ds, 'OtherPatientIDsSequence', None)
        try:
            for item in (seq or []):
                cand = getattr(item, 'PatientID', None)
                if cand and _is_pesel(str(cand)):
                    key = str(cand)
                    break
        except Exception:
            pass

    # 4) Fallback to PatientID (non-PESEL)
    if not key and pid:
        key = str(pid)

    # 5) Final fallback
    if not key:
        key = 'UNKNOWN'

    # Sanitize folder name
    safe = ''.join(ch if ch.isalnum() or ch in ('-', '_') else '_' for ch in key).strip('_')
    if not safe:
        safe = 'UNKNOWN'
    return safe[:64]


def build_storage_path(base: Path, ds) -> Path:
    """Build per-patient storage path using <PATIENT_KEY>/<PREFIX><SOPInstanceUID>.dcm.

    - One subdirectory per patient. Patient key prefers PESEL over PatientID.
    - Filenames are short: <PREFIX><SOPInstanceUID>.dcm
    - If SOPInstanceUID is missing, a random UUID fallback is used (NOUID_<uuid>.dcm)
      and deduplication cannot be guaranteed for such objects.
    """
    sopuid = getattr(ds, "SOPInstanceUID", None)
    if sopuid:
        prefix = _modality_prefix(ds)
        fname = f"{prefix}{sopuid}.dcm"
    else:
        # Fallback name when SOPInstanceUID is missing; avoid date in filename
        fname = f"NOUID_{uuid.uuid4().hex}.dcm"
    patient_dir = base / _patient_key(ds)
    ensure_dir(patient_dir)
    return patient_dir / fname


class RTStorageSCP:
    def __init__(self, ae_title: str, bind: str, port: int, storage_dir: str, log_file: str, log_level: str, enable_echo: bool = True, extra_sop_class_uids: Optional[list] = None):
        self.ae_title = ae_title
        self.bind = bind
        self.port = port
        self.storage_dir = Path(storage_dir)
        self.log_file = Path(log_file)
        self.log_level = log_level.upper()
        self.enable_echo = enable_echo
        self.extra_sop_class_uids = extra_sop_class_uids or []
        ensure_dir(self.storage_dir)
        ensure_dir(self.log_file.parent)
        self._server = None

        self._setup_logging()
        self._setup_ae()

    def _setup_logging(self) -> None:
        # Use standard logging
        import logging
        from logging.handlers import RotatingFileHandler

        self.logger = logging.getLogger("rt_storage_scp")
        level = getattr(logging, self.log_level, logging.INFO)
        self.logger.setLevel(level)

        fmt = logging.Formatter("%(asctime)s [%(levelname)s] %(message)s")

        # File handler
        fh = RotatingFileHandler(self.log_file, maxBytes=2 * 1024 * 1024, backupCount=3)
        fh.setFormatter(fmt)
        fh.setLevel(level)
        self.logger.addHandler(fh)

        # Console handler
        ch = logging.StreamHandler()
        ch.setFormatter(fmt)
        ch.setLevel(level)
        self.logger.addHandler(ch)

    def _setup_ae(self) -> None:
        # Initialize AE and supported presentation contexts for all storage SOP Classes
        self.ae = AE(ae_title=self.ae_title)
        storage_uids = [cx.abstract_syntax for cx in AllStoragePresentationContexts]
        for uid in storage_uids:
            self.ae.add_supported_context(uid, ALL_TRANSFER_SYNTAXES)

        # Add any extra/private SOP Class UIDs (e.g., vendor-specific like Varian)
        for uid in self.extra_sop_class_uids:
            try:
                self.ae.add_supported_context(str(uid), ALL_TRANSFER_SYNTAXES)
                # Log for visibility
                # Defer logger existence until after setup
            except Exception:
                pass

        if self.enable_echo:
            # Verification SOP Class UID '1.2.840.10008.1.1'
            self.ae.add_supported_context('1.2.840.10008.1.1')

        # Register event handlers
        handlers = [
            (evt.EVT_REQUESTED, self.handle_assoc_requested),
            (evt.EVT_C_STORE, self.handle_store),
            (evt.EVT_ACCEPTED, self.handle_assoc_accepted),
            (evt.EVT_ABORTED, self.handle_assoc_aborted),
            (evt.EVT_REJECTED, self.handle_assoc_rejected),
        ]
        self.handlers = handlers

    # Event handlers
    @staticmethod
    def _safe_aet(value) -> str:
        try:
            if isinstance(value, bytes):
                return value.decode('utf-8', errors='ignore').strip()
            return str(value).strip()
        except Exception:
            return "UNKNOWN"

    def handle_store(self, event) -> int:
        ds = event.dataset
        ds.file_meta = event.file_meta
        try:
            target = build_storage_path(self.storage_dir, ds)
            # Skip if already present (dedup by SOPInstanceUID across all patient dirs)
            sopuid = getattr(ds, "SOPInstanceUID", None)
            if sopuid:
                # Recursive match: any file ending with SOPInstanceUID.dcm (any patient folder, any prefix)
                existing = list(self.storage_dir.glob(f"**/*{sopuid}.dcm"))
                if existing:
                    from_aet = self._safe_aet(event.assoc.requestor.ae_title)
                    called_aet = self._safe_aet(event.assoc.acceptor.ae_title)
                    self.logger.info(f"Skipped existing: {existing[0]} | From AET={from_aet} | Called AET={called_aet}")
                    return 0x0000

            ds.save_as(str(target), write_like_original=False)
            # Be robust to str/bytes across pynetdicom versions
            from_aet = self._safe_aet(event.assoc.requestor.ae_title)
            called_aet = self._safe_aet(event.assoc.acceptor.ae_title)
            self.logger.info(f"Stored: {target} | From AET={from_aet} | Called AET={called_aet}")
            return 0x0000
        except Exception as e:
            self.logger.exception(f"Failed to store incoming object: {e}")
            return 0xA700  # Out of resources / Unable to store

    def handle_assoc_requested(self, event):
        """Dynamically add any requested abstract syntaxes to supported contexts.

        This allows accepting private/vendor SOP Class UIDs without pre-config.
        """
        try:
            # Build a set of currently supported abstract syntaxes
            current = {str(cx.abstract_syntax) for cx in getattr(self.ae, 'supported_contexts', [])}
            added = []
            for cx in getattr(event.requestor, 'requested_contexts', []) or []:
                as_uid = str(getattr(cx, 'abstract_syntax', ''))
                if as_uid and as_uid not in current:
                    try:
                        self.ae.add_supported_context(as_uid, ALL_TRANSFER_SYNTAXES)
                        added.append(as_uid)
                        current.add(as_uid)
                    except Exception:
                        # Continue trying others
                        pass
            if added:
                self.logger.debug(f"Dynamically added supported SOP Classes: {added}")
        except Exception:
            # Don't fail the association just because dynamic add failed
            pass

    def handle_assoc_accepted(self, event):
        assoc = event.assoc
        requestor = assoc.requestor
        ae_title = self._safe_aet(getattr(requestor, 'ae_title', 'UNKNOWN'))
        self.logger.info(f"Association accepted from {assoc.requestor.address}:{assoc.requestor.port} AET={ae_title}")

        # Log requested vs accepted presentation contexts for troubleshooting
        try:
            req_summary = []
            for cx in requestor.requested_contexts or []:
                abstract = str(getattr(cx, 'abstract_syntax', ''))
                ts = [str(ts) for ts in getattr(cx, 'transfer_syntax', [])]
                req_summary.append({"as": abstract, "ts": ts})
            self.logger.debug(f"Requested contexts: {req_summary}")

            acc_summary = []
            for cx in assoc.accepted_contexts or []:
                abstract = str(getattr(cx, 'abstract_syntax', ''))
                ts = str(getattr(cx, 'transfer_syntax', ''))
                acc_summary.append({"as": abstract, "ts": ts})
            self.logger.debug(f"Accepted contexts: {acc_summary}")
        except Exception:
            # Don't break association if logging fails
            pass

    def handle_assoc_aborted(self, event):
        self.logger.warning("Association aborted")

    def handle_assoc_rejected(self, event):
        self.logger.warning("Association rejected")

    def start(self, block: bool = True):
        self.logger.info(f"Starting Storage SCP on {self.bind}:{self.port} AE='{self.ae_title}' storage_dir='{self.storage_dir}'")
        # Discover and print local IPv4 addresses for convenience
        try:
            ips = self._list_local_ipv4()
            if ips:
                self.logger.info(f"Connect using any of: {', '.join(sorted(ips))}:{self.port}")
        except Exception:
            pass
        self._server = self.ae.start_server((self.bind, self.port), block=block, evt_handlers=self.handlers)
        return self._server

    def shutdown(self):
        if self._server is not None:
            self.logger.info("Shutting down Storage SCP...")
            self._server.shutdown()

    @staticmethod
    def _list_local_ipv4() -> list[str]:
        ips = set()
        # Primary outbound IP via UDP trick
        try:
            s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            s.connect(("8.8.8.8", 80))
            ips.add(s.getsockname()[0])
        except Exception:
            pass
        finally:
            try:
                s.close()
            except Exception:
                pass

        # Hostname resolution
        try:
            host = socket.gethostname()
            for addr in socket.getaddrinfo(host, None):
                if addr[0] == socket.AF_INET:
                    ips.add(addr[4][0])
        except Exception:
            pass

        # gethostbyname_ex
        try:
            host = socket.gethostname()
            _, _, addrs = socket.gethostbyname_ex(host)
            for a in addrs:
                ips.add(a)
        except Exception:
            pass

        # Always include localhost
        ips.add("127.0.0.1")
        # Remove 0.0.0.0 if present
        ips.discard("0.0.0.0")
        return list(ips)


def parse_args(argv=None) -> argparse.Namespace:
    p = argparse.ArgumentParser(description="DICOM-RT Storage Receiver (Storage SCP)")
    p.add_argument("--config", type=str, default=None, help="Path to YAML config file")
    p.add_argument("--ae-title", type=str, default=None, help="AE Title of this SCP")
    p.add_argument("--bind", type=str, default=None, help="Bind address (default 0.0.0.0)")
    p.add_argument("--port", type=int, default=None, help="Listen port (default 11112)")
    p.add_argument("--storage-dir", type=str, default=None, help="Directory to store received DICOM objects")
    p.add_argument("--log-file", type=str, default=None, help="Log file path (default ./logs/rt_store.log)")
    p.add_argument("--log-level", type=str, default=None, help="Log level: DEBUG, INFO, WARNING, ERROR (default INFO)")
    p.add_argument("--disable-echo", action="store_true", help="Disable C-ECHO support")
    return p.parse_args(argv)


def build_config(args: argparse.Namespace) -> dict:
    cfg = {
        "ae_title": "RTSTORE",
        "bind": "0.0.0.0",
        "port": 11112,
        "storage_dir": "./storage",
        "log_file": "./logs/rt_store.log",
        "log_level": "INFO",
        "enable_echo": True,
        "extra_sop_class_uids": [],
    }
    file_cfg = load_config(args.config)
    cfg.update({k: v for k, v in file_cfg.items() if v is not None})

    # CLI overrides
    if args.ae_title is not None:
        cfg["ae_title"] = args.ae_title
    if args.bind is not None:
        cfg["bind"] = args.bind
    if args.port is not None:
        cfg["port"] = args.port
    if args.storage_dir is not None:
        cfg["storage_dir"] = args.storage_dir
    if args.log_file is not None:
        cfg["log_file"] = args.log_file
    if args.log_level is not None:
        cfg["log_level"] = args.log_level
    if args.disable_echo:
        cfg["enable_echo"] = False

    return cfg


def main(argv=None) -> int:
    args = parse_args(argv)
    cfg = build_config(args)

    scp = RTStorageSCP(
        ae_title=cfg["ae_title"],
        bind=cfg["bind"],
        port=cfg["port"],
        storage_dir=cfg["storage_dir"],
        log_file=cfg["log_file"],
        log_level=cfg["log_level"],
        enable_echo=cfg["enable_echo"],
        extra_sop_class_uids=cfg.get("extra_sop_class_uids") or [],
    )

    # Graceful shutdown on SIGINT/SIGTERM when running blocking
    def _handle_signal(signum, frame):
        scp.shutdown()
        sys.exit(0)

    signal.signal(signal.SIGINT, _handle_signal)
    signal.signal(signal.SIGTERM, _handle_signal)

    scp.start(block=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
