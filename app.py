#!/usr/bin/env python3
"""
DICOM-RT Storage Receiver Service

Implements a Storage SCP using pynetdicom that accepts all storage SOP classes,
with a focus on DICOM-RT (RTPLAN, RTSTRUCT, RTDOSE, etc.).

Features:
- Configurable AE Title, bind address, port, storage directory
- Accepts all transfer syntaxes
- Concurrent connections (threaded server)
- Timestamped logging and file naming; per-patient directory using PESEL if available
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


def build_storage_path(base: Path, ds) -> Path:
    """Build target path based on date and patient identifier.

    If available, use ds.PatientID as PESEL to organize per patient.
    Fallback to "UNKNOWN" when missing.
    """
    date = datetime.now()
    patient_id = getattr(ds, "PatientID", None) or "UNKNOWN"
    # Normalize to safe folder name
    patient_id = str(patient_id).strip().replace(os.sep, "_")

    # SOP Class type hint in filename if possible
    sop_class = getattr(ds, "SOPClassUID", "")
    mod = getattr(ds, "Modality", "").upper() if getattr(ds, "Modality", None) else ""
    # Prefer Modality if provided, else RT type derived from SOP Class if known
    if not mod and sop_class:
        # Rough mapping for readability only
        if "RTSTRUCT" in sop_class or sop_class.endswith(".66.1"):
            mod = "RTSTRUCT"
        elif sop_class.endswith(".66.2"):
            mod = "RTPLAN"
        elif sop_class.endswith(".66.3"):
            mod = "RTDOSE"
        else:
            mod = "DICOM"

    # Build directory: <PESEL>/<MODALITY>_<yyyymmdd>
    date_key = date.strftime("%Y%m%d")
    target_dir = base / patient_id / f"{mod}_{date_key}"
    ensure_dir(target_dir)

    ts = date.strftime("%Y-%m-%dT%H-%M-%S.%f")[:-3]
    sopuid = getattr(ds, "SOPInstanceUID", "no_uid")
    fname = f"{ts}_{mod}_{sopuid}.dcm"
    return target_dir / fname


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
        fh = RotatingFileHandler(self.log_file, maxBytes=5 * 1024 * 1024, backupCount=3)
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
            # Ensure parent dir exists (should already exist)
            ensure_dir(target.parent)
            ds.save_as(str(target), write_like_original=False)
            # Be robust to str/bytes across pynetdicom versions
            from_aet = self._safe_aet(event.assoc.requestor.ae_title)
            called_aet = self._safe_aet(event.assoc.acceptor.ae_title)
            self.logger.info(f"Stored: {target} | From AET={from_aet} | Called AET={called_aet}")
            return 0x0000
        except Exception as e:
            self.logger.exception(f"Failed to store incoming object: {e}")
            return 0xA700  # Out of resources / Unable to store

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
        self._server = self.ae.start_server((self.bind, self.port), block=block, evt_handlers=self.handlers)
        return self._server

    def shutdown(self):
        if self._server is not None:
            self.logger.info("Shutting down Storage SCP...")
            self._server.shutdown()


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
