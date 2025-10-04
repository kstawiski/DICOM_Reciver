# DICOM-RT Storage Receiver Service

A lightweight Storage SCP that receives DICOM-RT objects (RTPLAN, RTSTRUCT, RTDOSE, etc.) over the standard DICOM networking protocol and stores them to disk with timestamped filenames. It interoperates with common DICOM clients.

## Features
- Storage SCP for DICOM-RT SOP Classes
- Configurable AE Title, bind address, port, and storage directory (via CLI or YAML)
- Accepts all transfer syntaxes, including compressed
- Concurrent connections supported (pynetdicom’s threaded server)
- Logging to file and console with timestamps
- Optional Verification (C-ECHO) support

## Quick start

1) Install dependencies

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
```

2) Run the server (default AE=RTSTORE, port=11112, storage=./storage)

```bash
python app.py --port 11112 --storage-dir ./storage --ae-title RTSTORE --bind 0.0.0.0
```

3) Send DICOM-RT from a client (example DCMTK storescu):

```bash
# Example only if you have DCMTK installed
storescu -aec RTSTORE 127.0.0.1 11112 /path/to/rtobject.dcm
```

4) Files will be saved under `./storage/<PESEL_or_PatientID>/<MODALITY>_<yyyymmdd>/` with names like:
`2025-10-04T12-34-56.789_RTSTRUCT_1.2.840....dcm`

## Configuration
You can pass options on the CLI or use a YAML file:

```bash
python app.py --config ./config.yaml
```

CLI flags override YAML.

Key options:
- ae_title: AE Title for this SCP (default: RTSTORE)
- bind: IP to listen on (default: 0.0.0.0)
- port: TCP port (default: 11112)
- storage_dir: Directory to store incoming files (default: ./storage)
- log_file: Log path (default: ./logs/rt_store.log)
- log_level: INFO | DEBUG | WARNING | ERROR (default: INFO)
- enable_echo: true/false to support Verification SOP (default: true)
 - extra_sop_class_uids: list of additional/private SOP Class UIDs to accept

## Interoperability
- Implements standard DICOM Storage SCP using pynetdicom
- Accepts all common transfer syntaxes
- Works with DCMTK, Orthanc, ARIA, and other SCUs that support DICOM Storage

If your client uses vendor/private SOP Class UIDs (e.g., “RT Plan Varian 1”), add those UIDs under `extra_sop_class_uids` in `config.yaml`. The server will advertise them and accept objects for those classes.

## Notes
- This service does NOT provide Query/Retrieve (Q/R); it’s a pure Storage SCP. See `Setup.md` for client settings.
- Ensure firewall allows inbound TCP to the chosen port.

## License
MIT