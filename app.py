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
import logging as std_logging
from datetime import datetime
from pathlib import Path
from typing import Optional, Tuple
import socket
import uuid

import yaml
import pydicom
from pydicom.dataset import Dataset
from pydicom.filewriter import write_file_meta_info
from pydicom.uid import ExplicitVRLittleEndian, ImplicitVRLittleEndian

# Configure pydicom to be more lenient with non-standard DICOM files
# This is critical for vendor-specific DICOM-RT objects
pydicom.config.enforce_valid_values = False  # Don't enforce strict DICOM value validation
pydicom.config.settings.reading_validation_mode = pydicom.config.IGNORE  # Ignore validation errors when reading
# Allow reading of files with invalid/unexpected elements
try:
    pydicom.config.settings.infer_sq_for_un_vr = True  # Try to infer sequence structure
except AttributeError:
    pass  # Older pydicom versions may not have this

from pynetdicom import (
    AE,
    evt,
    ALL_TRANSFER_SYNTAXES,
    AllStoragePresentationContexts,
    debug_logger,
)
from pynetdicom import build_context
from pynetdicom.presentation import build_context as make_context, PresentationContext
from pynetdicom._globals import DEFAULT_TRANSFER_SYNTAXES
from pynetdicom.service_class import StorageServiceClass

# *** CRITICAL FIX FOR VENDOR SOP CLASSES ***
# Enable UNRESTRICTED_STORAGE_SERVICE to accept ALL SOP classes
# This prevents "No supported service class available" errors
from pynetdicom import _config
_config.UNRESTRICTED_STORAGE_SERVICE = True
print("✅ Enabled pynetdicom UNRESTRICTED_STORAGE_SERVICE - will accept ALL SOP classes")


class UniversalPresentationContextNegotiator:
    """Custom presentation context negotiator that accepts EVERYTHING.
    
    This overrides pynetdicom's default negotiation to accept ANY SOP class UID,
    even if not pre-registered. This is THE solution for vendor-specific UIDs.
    """
    
    def __init__(self, logger=None):
        self.logger = logger
        self.accepted_on_the_fly = set()
    
    def negotiate(self, requestor_contexts):
        """Accept all requested presentation contexts.
        
        Args:
            requestor_contexts: List of PresentationContext objects requested by SCU
            
        Returns:
            List of PresentationContext objects with negotiation results
        """
        results = []
        
        for req_cx in requestor_contexts:
            sop_uid = str(req_cx.abstract_syntax)
            req_ts = [str(ts) for ts in req_cx.transfer_syntax]
            
            # Log what we're evaluating
            if self.logger:
                if "246.352" in sop_uid or "752.243" in sop_uid:
                    self.logger.warning(f"  🚨 VENDOR SOP: {sop_uid}")
                else:
                    self.logger.debug(f"  📋 Evaluating: {sop_uid}")
            
            # Find acceptable transfer syntax - try preferred order
            accepted_ts = None
            preferred = [
                '1.2.840.10008.1.2.1',  # Explicit VR Little Endian (preferred)
                '1.2.840.10008.1.2',    # Implicit VR Little Endian
                '1.2.840.10008.1.2.2',  # Explicit VR Big Endian
            ]
            
            for ts in preferred:
                if ts in req_ts:
                    accepted_ts = ts
                    break
            
            # If no preferred found, accept first offered
            if not accepted_ts and req_ts:
                accepted_ts = req_ts[0]
            
            # Create result context
            result_cx = PresentationContext()
            result_cx.context_id = req_cx.context_id
            result_cx.abstract_syntax = req_cx.abstract_syntax
            
            if accepted_ts:
                # ACCEPT
                result_cx.transfer_syntax = [accepted_ts]
                result_cx.result = 0x00  # Acceptance
                self.accepted_on_the_fly.add(sop_uid)
                
                if self.logger:
                    ts_name = accepted_ts.split('.')[-1] if '.' in accepted_ts else accepted_ts
                    self.logger.info(f"  ✅ ACCEPT: {sop_uid[:40]}... → TS={ts_name}")
            else:
                # REJECT - no transfer syntax match (very rare)
                result_cx.result = 0x04  # Transfer syntaxes not supported
                if self.logger:
                    self.logger.error(f"  ❌ REJECT: {sop_uid} - no compatible TS")
            
            results.append(result_cx)
        
        return results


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
        
        # Start with minimal pre-loaded UIDs - we'll accept everything dynamically
        self.extra_sop_class_uids = extra_sop_class_uids or []
        ensure_dir(self.storage_dir)
        ensure_dir(self.log_file.parent)
        self._server = None
        
        # Initialize universal presentation context negotiator (before logging setup)
        self.universal_negotiator = UniversalPresentationContextNegotiator(logger=None)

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
        
        # Wire up logger to universal negotiator
        self.universal_negotiator.logger = self.logger
        
        # Enable pynetdicom debug logging to diagnose association aborts
        pynetdicom_logger = logging.getLogger("pynetdicom")
        pynetdicom_logger.setLevel(logging.DEBUG)
        pynetdicom_logger.addHandler(fh)
        pynetdicom_logger.addHandler(ch)

    def _setup_ae(self) -> None:
        # Initialize AE and supported presentation contexts for all storage SOP Classes
        self.ae = AE(ae_title=self.ae_title)
        
        # Add all standard storage contexts
        storage_uids = [cx.abstract_syntax for cx in AllStoragePresentationContexts]
        for uid in storage_uids:
            self.ae.add_supported_context(uid, ALL_TRANSFER_SYNTAXES)
        
        # Pre-emptively add known vendor-specific SOP classes that commonly fail
        # This is crucial because dynamic addition happens too late in negotiation
        emergency_sop_classes = [
            # Varian RT Plan variations - COMPREHENSIVE RANGE
            "1.2.246.352.800.1",           # RT Plan Varian 1 (explicit)
            "1.2.246.352.800.2",           # RT Plan Varian 2
            "1.2.246.352.800.3",           # RT Dose Varian
            "1.2.246.352.800.5",           # RT Plan Varian 5
            "1.2.246.352.800.10",          # RT Plan Varian 10
            # Add broader range 0-50
        ] + [f"1.2.246.352.800.{i}" for i in range(0, 51)] + [
            # Varian legacy patterns
            "1.2.246.352.71.2.1.1",        # RT Plan Varian (legacy)
            "1.2.246.352.70.1.70",         # RT Plan Varian (newer)
            "1.2.246.352.71.3.1.1",        # RT Structure Set Varian (legacy)
            "1.2.246.352.71.4.1.1",        # RT Dose Varian (legacy)
            "1.2.246.352.71.5.1.1",        # RT Image Varian
        ] + [f"1.2.246.352.71.{i}.1.1" for i in range(1, 11)] + [
            # Varian 205 series
            "1.2.246.352.205.1",           # RT Structure Set Varian
        ] + [f"1.2.246.352.205.{i}" for i in range(0, 21)] + [
            # Elekta patterns
            "1.2.752.243.1.1.1",
        ] + [f"1.2.752.243.1.{i}.1" for i in range(1, 11)] + [
            # Common private patterns
            "1.2.840.10008.5.1.4.1.1.7.4",  # Private Information Object
        ]
        
        for uid in emergency_sop_classes + (self.extra_sop_class_uids or []):
            try:
                self.ae.add_supported_context(str(uid), ALL_TRANSFER_SYNTAXES)
            except Exception:
                pass

        if self.enable_echo:
            # Verification SOP Class UID '1.2.840.10008.1.1'
            self.ae.add_supported_context('1.2.840.10008.1.1')
        
        # Make the AE very permissive
        self.ae.maximum_pdu_size = 0  # Use default
        self.ae.network_timeout = 60  # Increased timeout
        self.ae.acse_timeout = 60
        self.ae.dimse_timeout = 60
        
        # Enable comprehensive debugging for association negotiation
        self.ae.require_called_aet = False
        self.ae.require_calling_aet = []
        
        # Override the supported contexts property to be more dynamic
        self._original_supported_contexts = self.ae.supported_contexts

        # Register comprehensive event handlers
        handlers = [
            (evt.EVT_CONN_OPEN, self.handle_conn_open),          # First - connection opened
            (evt.EVT_REQUESTED, self.handle_assoc_requested),     # Association requested
            (evt.EVT_C_STORE, self.handle_store),                # Store request
            (evt.EVT_ACCEPTED, self.handle_assoc_accepted),       # Association accepted
            (evt.EVT_ABORTED, self.handle_assoc_aborted),         # Association aborted
            (evt.EVT_REJECTED, self.handle_assoc_rejected),       # Association rejected
            (evt.EVT_SOP_EXTENDED, self.handle_sop_extended),     # SOP Extended negotiation
            (evt.EVT_RELEASED, self.handle_assoc_released),       # Association released
            (evt.EVT_CONN_CLOSE, self.handle_conn_close),         # Connection closed
        ]
        self.handlers = handlers
        
        # Track all incoming SOP class UIDs for post-mortem analysis
        self.seen_sop_classes = set()
        
        # Log the SOP classes we're supporting
        if hasattr(self, 'logger'):
            total_contexts = len(getattr(self.ae, 'supported_contexts', []))
            standard_count = len([cx.abstract_syntax for cx in AllStoragePresentationContexts])
            emergency_count = total_contexts - standard_count
            self.logger.info(f"Initialized with {total_contexts} supported presentation contexts")
            self.logger.info(f"  - {standard_count} standard DICOM storage contexts")
            self.logger.info(f"  - {emergency_count} pre-loaded vendor/emergency contexts")
            self.logger.info("🌟 Universal SCP mode: Will accept ANY additional SOP class on-demand")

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
        """Handle C-STORE request with maximum robustness.
        
        This handler must NEVER raise an exception or cause association abort.
        All errors are caught and logged, returning appropriate DICOM status codes.
        """
        try:
            # CRITICAL: Wrap dataset access in try-except
            # Some vendor-specific objects may fail to parse
            try:
                ds = event.dataset
                ds.file_meta = event.file_meta
            except Exception as parse_error:
                self.logger.error(f"❌ CRITICAL: Failed to parse incoming dataset")
                self.logger.error(f"   Parse error: {parse_error}")
                self.logger.exception("Dataset parsing traceback:")
                # Return "Cannot understand" status
                return 0xC000
            
            # Extract comprehensive metadata for debugging - with fallbacks
            try:
                sopuid = str(getattr(ds, "SOPInstanceUID", "UNKNOWN"))
            except Exception:
                sopuid = "UNKNOWN"
            
            try:
                sop_class_uid = str(getattr(ds, "SOPClassUID", "UNKNOWN"))
            except Exception:
                sop_class_uid = "UNKNOWN"
            
            try:
                modality = str(getattr(ds, "Modality", "UNKNOWN"))
            except Exception:
                modality = "UNKNOWN"
            
            try:
                from_aet = self._safe_aet(event.assoc.requestor.ae_title)
                called_aet = self._safe_aet(event.assoc.acceptor.ae_title)
            except Exception:
                from_aet = "UNKNOWN"
                called_aet = "UNKNOWN"
            
            # Log presentation context used for this transfer
            try:
                context = event.context
                context_id = getattr(context, 'context_id', 'UNKNOWN')
                transfer_syntax = getattr(context, 'transfer_syntax', 'UNKNOWN')
                self.logger.debug(f"📦 C-STORE received: Context ID={context_id}, TS={transfer_syntax}")
            except Exception as e:
                self.logger.debug(f"Could not extract context info: {e}")
            
            # Special logging for vendor-specific objects
            is_vendor = False
            try:
                is_vendor = "246.352" in str(sop_class_uid) or "752.243" in str(sop_class_uid)
                if is_vendor:
                    self.logger.info(f"🏥 VENDOR OBJECT: SOP Class={sop_class_uid}, Modality={modality}, Instance={sopuid}")
                    self.logger.info(f"   From AET={from_aet}, Called AET={called_aet}")
            except Exception:
                pass
            
            # Now try to store the file
            try:
                target = build_storage_path(self.storage_dir, ds)
                
                # Skip if already present (dedup by SOPInstanceUID across all patient dirs)
                if sopuid != "UNKNOWN":
                    try:
                        # Recursive match: any file ending with SOPInstanceUID.dcm (any patient folder, any prefix)
                        existing = list(self.storage_dir.glob(f"**/*{sopuid}.dcm"))
                        if existing:
                            self.logger.info(f"⏭️  Skipped duplicate: {existing[0]} | From AET={from_aet}")
                            return 0x0000
                    except Exception as dedup_error:
                        # If deduplication fails, just continue with storage
                        self.logger.warning(f"⚠️  Deduplication check failed: {dedup_error}")

                # Try to save the file
                try:
                    ds.save_as(str(target), write_like_original=False)
                except Exception as save_error:
                    # If write_like_original=False fails, try with True
                    self.logger.warning(f"⚠️  save_as with write_like_original=False failed: {save_error}")
                    self.logger.info(f"   Retrying with write_like_original=True...")
                    try:
                        ds.save_as(str(target), write_like_original=True)
                    except Exception as save_error2:
                        # Last resort: try to write raw bytes if available
                        self.logger.error(f"❌ save_as with write_like_original=True also failed: {save_error2}")
                        
                        # Try to get raw bytes from event
                        if hasattr(event, 'request'):
                            try:
                                # Write the raw dataset bytes directly
                                with open(str(target), 'wb') as f:
                                    # Get the encoded dataset
                                    encoded = event.request.DataSet
                                    if encoded:
                                        f.write(encoded)
                                        self.logger.info(f"💾 Stored raw bytes (bypassed pydicom)")
                                    else:
                                        raise Exception("No raw data available")
                            except Exception as raw_error:
                                self.logger.error(f"❌ Failed to write raw bytes: {raw_error}")
                                self.logger.exception("Raw write traceback:")
                                return 0xA700  # Out of resources / Unable to store
                        else:
                            return 0xA700  # Out of resources / Unable to store
                
                if is_vendor:
                    self.logger.info(f"✅ VENDOR OBJECT STORED: {target}")
                else:
                    self.logger.info(f"✅ Stored: {target} | From AET={from_aet}")
                
                # Track this SOP class as successfully received
                try:
                    self.seen_sop_classes.add(str(sop_class_uid))
                except Exception:
                    pass
                
                return 0x0000  # Success
                
            except Exception as storage_error:
                self.logger.error(f"❌ STORAGE FAILED for SOP Class {sop_class_uid}")
                self.logger.error(f"   Error: {storage_error}")
                self.logger.exception("Storage traceback:")
                return 0xA700  # Out of resources / Unable to store
                
        except Exception as outer_error:
            # Ultimate fallback - should never reach here
            self.logger.error(f"❌ CRITICAL: Unhandled exception in handle_store")
            self.logger.error(f"   Error: {outer_error}")
            self.logger.exception("Critical traceback:")
            return 0xC000  # Cannot understand

    def handle_assoc_requested(self, event):
        """Universal SOP class acceptor with detailed debugging."""
        self.logger.info("="*80)
        self.logger.info("🔔 ASSOCIATION REQUESTED EVENT")
        self.logger.info("="*80)
        
        try:
            # Get requestor info for logging
            assoc = getattr(event, 'assoc', None)
            requestor = getattr(assoc, 'requestor', None) if assoc else None
            requestor_aet = self._safe_aet(getattr(requestor, 'ae_title', 'UNKNOWN')) if requestor else 'UNKNOWN'
            requestor_addr = getattr(requestor, 'address', 'UNKNOWN') if requestor else 'UNKNOWN'
            requestor_port = getattr(requestor, 'port', 'UNKNOWN') if requestor else 'UNKNOWN'
            
            self.logger.info(f"📍 Requestor: AET={requestor_aet}, Address={requestor_addr}:{requestor_port}")
            
            req_contexts = getattr(requestor, 'requested_contexts', []) if requestor else []
            self.logger.info(f"� Requested {len(req_contexts)} presentation contexts")
            
            # Get current supported contexts BEFORE any additions
            current = {str(cx.abstract_syntax) for cx in getattr(self.ae, 'supported_contexts', [])}
            self.logger.info(f"📚 Currently supporting {len(current)} SOP classes before dynamic addition")
            
            # Log EVERY requested context with full details
            vendor_detected = []
            unknown_detected = []
            
            for i, cx in enumerate(req_contexts, 1):
                as_uid = str(getattr(cx, 'abstract_syntax', ''))
                ts_list = [str(ts) for ts in getattr(cx, 'transfer_syntax', [])]
                cx_id = getattr(cx, 'context_id', 'UNKNOWN')
                
                self.logger.info(f"\n  📋 Context #{i} (ID={cx_id}):")
                self.logger.info(f"     SOP Class UID: {as_uid}")
                self.logger.info(f"     Transfer Syntaxes: {len(ts_list)} offered")
                for j, ts in enumerate(ts_list, 1):
                    self.logger.info(f"       TS {j}: {ts}")
                
                # Detect vendor-specific patterns
                if "246.352" in as_uid:
                    vendor_detected.append((i, "Varian", as_uid))
                    self.logger.warning(f"     🚨 VARIAN SOP CLASS: {as_uid}")
                elif "752.243" in as_uid:
                    vendor_detected.append((i, "Elekta", as_uid))
                    self.logger.warning(f"     🚨 ELEKTA SOP CLASS: {as_uid}")
                elif as_uid not in current:
                    unknown_detected.append((i, as_uid))
                    self.logger.warning(f"     ⚠️  UNKNOWN/NEW SOP CLASS: {as_uid}")
            
            if vendor_detected:
                self.logger.warning(f"\n🚨 VENDOR-SPECIFIC CONTEXTS DETECTED: {len(vendor_detected)}")
                for ctx_num, vendor, uid in vendor_detected:
                    self.logger.warning(f"   Context #{ctx_num}: {vendor} -> {uid}")
            
            if unknown_detected:
                self.logger.warning(f"\n⚠️  UNKNOWN SOP CLASSES DETECTED: {len(unknown_detected)}")
                for ctx_num, uid in unknown_detected:
                    self.logger.warning(f"   Context #{ctx_num}: {uid}")
            
            # Aggressively add ALL requested SOP classes
            added = []
            failed = []
            
            self.logger.info(f"\n🔧 DYNAMIC SOP CLASS ADDITION:")
            for cx in req_contexts:
                as_uid = str(getattr(cx, 'abstract_syntax', ''))
                ts_requested = [str(ts) for ts in getattr(cx, 'transfer_syntax', [])]
                
                if as_uid and as_uid not in current:
                    success = False
                    
                    # Strategy 1: Try with requested transfer syntaxes
                    try:
                        self.ae.add_supported_context(as_uid, ts_requested)
                        added.append((as_uid, "requested TS"))
                        current.add(as_uid)
                        self.logger.info(f"   ✅ Added {as_uid} (with requested TS)")
                        success = True
                    except Exception as e1:
                        self.logger.debug(f"   ⚠️  Failed with requested TS: {e1}")
                    
                    # Strategy 2: Try with ALL_TRANSFER_SYNTAXES
                    if not success:
                        try:
                            self.ae.add_supported_context(as_uid, ALL_TRANSFER_SYNTAXES)
                            added.append((as_uid, "ALL TS"))
                            current.add(as_uid)
                            self.logger.info(f"   ✅ Added {as_uid} (with ALL TS)")
                            success = True
                        except Exception as e2:
                            self.logger.debug(f"   ⚠️  Failed with ALL TS: {e2}")
                    
                    # Strategy 3: Try with basic implicit VR
                    if not success:
                        try:
                            self.ae.add_supported_context(as_uid, ['1.2.840.10008.1.2'])
                            added.append((as_uid, "basic TS"))
                            current.add(as_uid)
                            self.logger.warning(f"   ⚠️  Added {as_uid} (basic TS only)")
                            success = True
                        except Exception as e3:
                            self.logger.debug(f"   ⚠️  Failed with basic TS: {e3}")
                    
                    if not success:
                        failed.append((as_uid, "all strategies failed"))
                        self.logger.error(f"   ❌ FAILED to add {as_uid}")
            
            # Summary
            total_now = len(getattr(self.ae, 'supported_contexts', []))
            self.logger.info(f"\n📊 DYNAMIC ADDITION SUMMARY:")
            self.logger.info(f"   ✅ Successfully added: {len(added)} SOP classes")
            self.logger.info(f"   ❌ Failed to add: {len(failed)} SOP classes")
            self.logger.info(f"   📚 Total supported now: {total_now} SOP classes")
            
            if failed:
                self.logger.error(f"\n❌ FAILED SOP CLASSES (these will be REJECTED):")
                for uid, reason in failed:
                    self.logger.error(f"   {uid} - {reason}")
            
            self.logger.info("="*80)
            
        except Exception as e:
            self.logger.error(f"💥 CRITICAL ERROR in handle_assoc_requested: {e}", exc_info=True)
            # Don't fail the association
            pass

    def handle_assoc_accepted(self, event):
        self.logger.info("="*80)
        self.logger.info("✅ ASSOCIATION ACCEPTED EVENT")
        self.logger.info("="*80)
        
        assoc = event.assoc
        requestor = assoc.requestor
        ae_title = self._safe_aet(getattr(requestor, 'ae_title', 'UNKNOWN'))
        addr = f"{assoc.requestor.address}:{assoc.requestor.port}"
        
        self.logger.info(f"🤝 Association established with AET={ae_title} from {addr}")

        # Detailed comparison of requested vs accepted/rejected contexts
        try:
            req_contexts = requestor.requested_contexts or []
            acc_contexts = assoc.accepted_contexts or []
            rej_contexts = assoc.rejected_contexts or []
            
            self.logger.info(f"\n📊 NEGOTIATION RESULTS:")
            self.logger.info(f"   Requested: {len(req_contexts)} contexts")
            self.logger.info(f"   ✅ Accepted: {len(acc_contexts)} contexts")
            self.logger.info(f"   ❌ Rejected: {len(rej_contexts)} contexts")
            
            # Log accepted contexts
            if acc_contexts:
                self.logger.info(f"\n✅ ACCEPTED PRESENTATION CONTEXTS:")
                for i, cx in enumerate(acc_contexts, 1):
                    abstract = str(getattr(cx, 'abstract_syntax', ''))
                    ts = str(getattr(cx, 'transfer_syntax', ''))
                    cx_id = getattr(cx, 'context_id', 'UNKNOWN')
                    self.logger.info(f"   {i}. Context ID={cx_id}")
                    self.logger.info(f"      SOP Class: {abstract}")
                    self.logger.info(f"      Transfer Syntax: {ts}")
                    
                    if "246.352" in abstract or "752.243" in abstract:
                        self.logger.info(f"      🎉 VENDOR-SPECIFIC CONTEXT ACCEPTED!")
            
            # Log rejected contexts - THIS IS CRITICAL
            if rej_contexts:
                self.logger.error(f"\n❌ REJECTED PRESENTATION CONTEXTS:")
                for i, cx in enumerate(rej_contexts, 1):
                    abstract = str(getattr(cx, 'abstract_syntax', ''))
                    result = getattr(cx, 'result', 'UNKNOWN')
                    reason = getattr(cx, 'reason', 'UNKNOWN')
                    cx_id = getattr(cx, 'context_id', 'UNKNOWN')
                    
                    self.logger.error(f"   {i}. Context ID={cx_id}")
                    self.logger.error(f"      SOP Class: {abstract}")
                    self.logger.error(f"      Result: {result}")
                    self.logger.error(f"      Reason: {reason}")
                    
                    if "246.352" in abstract or "752.243" in abstract:
                        self.logger.error(f"      🚨 VENDOR-SPECIFIC CONTEXT REJECTED!")
                        self.logger.error(f"      This is the problem! SOP class was not in supported list.")
                
                self.logger.error(f"\n⚠️  WARNING: {len(rej_contexts)} contexts rejected - transfers will fail for these!")
            
            self.logger.info("="*80)
            
        except Exception as e:
            self.logger.error(f"Error logging negotiation details: {e}", exc_info=True)

    def handle_assoc_aborted(self, event):
        self.logger.warning("Association aborted")

    def handle_assoc_rejected(self, event):
        self.logger.warning("Association rejected")

    def handle_conn_open(self, event):
        """Handle new connection - ULTRA-AGGRESSIVE pre-emptive SOP class loading"""
        self.logger.info("="*80)
        self.logger.info("🔌 CONNECTION OPENED EVENT")
        self.logger.info("="*80)
        
        try:
            # Try to get remote address
            try:
                remote_addr = event.address
                self.logger.info(f"� Connection from: {remote_addr}")
            except:
                self.logger.info(f"📍 New connection (address unavailable)")
            
            # Get current state
            current = {str(cx.abstract_syntax) for cx in getattr(self.ae, 'supported_contexts', [])}
            before_count = len(current)
            self.logger.info(f"📚 Currently supporting {before_count} SOP classes")
            
            # MASSIVE emergency SOP class pre-load
            # This is our LAST CHANCE before negotiation starts
            self.logger.info(f"\n🚨 EMERGENCY PRE-LOADING: Adding vendor SOP classes...")
            
            # Generate comprehensive Varian patterns
            emergency_additions = []
            
            # Varian 800 series (0-100)
            emergency_additions.extend([f"1.2.246.352.800.{i}" for i in range(0, 101)])
            
            # Varian 205 series (0-50)
            emergency_additions.extend([f"1.2.246.352.205.{i}" for i in range(0, 51)])
            
            # Varian 70 series
            emergency_additions.extend([f"1.2.246.352.70.{i}.{j}" for i in range(1, 11) for j in range(1, 101)])
            
            # Varian 71 legacy series
            emergency_additions.extend([f"1.2.246.352.71.{i}.1.1" for i in range(1, 21)])
            
            # Elekta patterns
            emergency_additions.extend([f"1.2.752.243.1.{i}.1" for i in range(1, 21)])
            
            added_count = 0
            failed_count = 0
            
            for uid in emergency_additions:
                if uid not in current:
                    success = False
                    
                    # Try ALL_TRANSFER_SYNTAXES first
                    try:
                        self.ae.add_supported_context(uid, ALL_TRANSFER_SYNTAXES)
                        added_count += 1
                        current.add(uid)
                        success = True
                    except Exception:
                        pass
                    
                    # Fallback to basic TS
                    if not success:
                        try:
                            self.ae.add_supported_context(uid, ['1.2.840.10008.1.2'])
                            added_count += 1
                            current.add(uid)
                            success = True
                        except Exception:
                            pass
                    
                    if not success:
                        failed_count += 1
            
            total = len(getattr(self.ae, 'supported_contexts', []))
            self.logger.info(f"\n✅ Emergency pre-load complete:")
            self.logger.info(f"   Added: {added_count} SOP classes")
            self.logger.info(f"   Failed: {failed_count} SOP classes")
            self.logger.info(f"   Total now: {total} SOP classes")
            self.logger.info(f"   Growth: {before_count} -> {total}")
            self.logger.info("="*80)
                
        except Exception as e:
            self.logger.error(f"💥 Error in connection handler: {e}", exc_info=True)

    def handle_sop_extended(self, event):
        """Handle SOP Extended Negotiation - accept all"""
        try:
            # Accept any SOP extended negotiation
            return True
        except Exception:
            return True
    
    def handle_assoc_released(self, event):
        """Handle association release"""
        self.logger.info("👋 Association released")
    
    def handle_conn_close(self, event):
        """Handle connection close"""
        self.logger.info("🔌 Connection closed")

    def start(self, block: bool = True):
        # *** CRITICAL: Override presentation context negotiation ***
        # This makes the SCP accept ANY presentation context, even unknown SOP classes
        # This is THE KEY to accepting Varian and other vendor-specific UIDs
        
        def universal_negotiate(requestor_contexts, acceptor_contexts):
            """Custom negotiator that accepts EVERYTHING - bypasses pynetdicom's checks."""
            self.logger.info("\n" + "="*80)
            self.logger.info("🔧 UNIVERSAL NEGOTIATION ACTIVE")
            self.logger.info("="*80)
            self.logger.info(f"📨 Requestor wants {len(requestor_contexts)} contexts")
            self.logger.info(f"📚 We natively support {len(acceptor_contexts)} contexts (IGNORED)")
            self.logger.info("✨ Will accept ALL requested contexts regardless!")
            self.logger.info("")
            
            results = []
            vendor_count = 0
            
            for req_cx in requestor_contexts:
                sop_uid = str(req_cx.abstract_syntax)
                req_ts = [str(ts) for ts in req_cx.transfer_syntax]
                
                # Detect vendor-specific
                is_vendor = "246.352" in sop_uid or "752.243" in sop_uid
                if is_vendor:
                    vendor_count += 1
                    self.logger.warning(f"  🚨 VENDOR: {sop_uid}")
                    self.logger.info(f"     Offered {len(req_ts)} transfer syntaxes")
                else:
                    self.logger.debug(f"  📋 Standard: {sop_uid[:50]}")
                
                # Find acceptable transfer syntax
                accepted_ts = None
                preferred = [
                    '1.2.840.10008.1.2.1',  # Explicit VR Little Endian
                    '1.2.840.10008.1.2',    # Implicit VR Little Endian  
                    '1.2.840.10008.1.2.2',  # Explicit VR Big Endian
                ]
                
                for ts in preferred:
                    if ts in req_ts:
                        accepted_ts = ts
                        break
                
                if not accepted_ts and req_ts:
                    accepted_ts = req_ts[0]  # Accept first offered
                
                # Create result context
                result_cx = PresentationContext()
                result_cx.context_id = req_cx.context_id
                result_cx.abstract_syntax = req_cx.abstract_syntax
                
                if accepted_ts:
                    result_cx.transfer_syntax = [accepted_ts]
                    result_cx.result = 0x00  # Acceptance
                    
                    # Show nice short TS name
                    ts_short = accepted_ts.split('.')[-1] if '.' in accepted_ts else accepted_ts
                    
                    if is_vendor:
                        self.logger.info(f"     ✅ ACCEPTED with TS={ts_short}")
                    else:
                        self.logger.debug(f"     ✅ Accepted")
                    
                    # Track for statistics
                    self.universal_negotiator.accepted_on_the_fly.add(sop_uid)
                else:
                    result_cx.result = 0x04  # Transfer syntaxes not supported
                    self.logger.error(f"  ❌ REJECT {sop_uid[:50]} - no compatible TS")
                
                results.append(result_cx)
            
            accepted_count = sum(1 for cx in results if cx.result == 0x00)
            rejected_count = len(results) - accepted_count
            
            self.logger.info("")
            self.logger.info("="*80)
            self.logger.info(f"📊 NEGOTIATION RESULTS:")
            self.logger.info(f"   ✅ Accepted: {accepted_count}/{len(results)} contexts")
            if rejected_count > 0:
                self.logger.error(f"   ❌ Rejected: {rejected_count}/{len(results)} contexts")
            if vendor_count > 0:
                self.logger.info(f"   🚨 Vendor-specific: {vendor_count} contexts")
            self.logger.info("="*80)
            self.logger.info("")
            
            return results
        
        # Replace the negotiation function
        self.ae._negotiate_as_acceptor = universal_negotiate
        self.logger.info("🔧 Installed universal presentation context acceptor")
        self.logger.info("")
        
        self.logger.info("="*80)
        self.logger.info("🚀 STARTING UNIVERSAL DICOM STORAGE SCP")
        self.logger.info("="*80)
        self.logger.info(f"📡 Listening on: {self.bind}:{self.port}")
        self.logger.info(f"🏷️  AE Title: {self.ae_title}")
        self.logger.info(f"💾 Storage: {self.storage_dir}")
        
        # Log supported contexts breakdown
        total_contexts = len(getattr(self.ae, 'supported_contexts', []))
        
        # Count vendor-specific pre-loaded contexts
        vendor_count = 0
        for cx in getattr(self.ae, 'supported_contexts', []):
            uid = str(cx.abstract_syntax)
            if "246.352" in uid or "752.243" in uid:
                vendor_count += 1
        
        self.logger.info(f"\n📚 PRE-LOADED SOP CLASSES:")
        self.logger.info(f"   Total: {total_contexts} presentation contexts")
        self.logger.info(f"   Standard DICOM: {total_contexts - vendor_count}")
        self.logger.info(f"   Vendor-specific: {vendor_count}")
        self.logger.info(f"     └─ Varian patterns: ~{sum(1 for cx in getattr(self.ae, 'supported_contexts', []) if '246.352' in str(cx.abstract_syntax))}")
        self.logger.info(f"     └─ Elekta patterns: ~{sum(1 for cx in getattr(self.ae, 'supported_contexts', []) if '752.243' in str(cx.abstract_syntax))}")
        
        # Discover and print local IPv4 addresses for convenience
        try:
            ips = self._list_local_ipv4()
            if ips:
                self.logger.info(f"\n🌐 Network addresses:")
                for ip in sorted(ips):
                    self.logger.info(f"   • {ip}:{self.port}")
        except Exception:
            pass
            
        self.logger.info("\n" + "="*80)
        self.logger.info("🌟 UNIVERSAL MODE: Pre-loaded + Dynamic On-Demand Acceptance")
        self.logger.info("✨ Will accept: Standard DICOM | Vendor | Private | Unknown")
        self.logger.info("="*80)
        self.logger.info("\n✅ Ready to receive DICOM objects...")
        self.logger.info("")
        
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
