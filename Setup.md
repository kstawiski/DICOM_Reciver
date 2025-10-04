# Client Setup (DICOM-RT Storage Receiver)

Use these details on the client machine to send DICOM-RT objects to this service.

- Server AE Title: RTSTORE (configurable)
- Server IP/Hostname: <your_server_ip_or_hostname>
- Server Port: 11112 (configurable)
- Q/R Service: false (this service does not implement Query/Retrieve)
- Storage Service: true
- Client AE Title: ARIA

If your client requires specifying both local and remote AEs:
- Local (Client) AE Title: ARIA
- Remote (Server) AE Title: RTSTORE (or your configured AE)

## Examples

- DCMTK storescu example:
  - Remote AE: RTSTORE
  - Remote Host: 10.0.0.5
  - Remote Port: 11112
  - Local AE: ARIA

- Varian ARIA configuration:
  - Destination AE Title: RTSTORE
  - Host/IP: 10.0.0.5
  - Port: 11112
  - Q/R: false
  - Storage: true

Ensure the server port is reachable (firewall open) and the AE Title matches exactly.

## Optional Verification (C-ECHO)
If `enable_echo` is true in `config.yaml` (default), clients may test connectivity using C-ECHO.

- Verification AE Title: RTSTORE
- Host/IP: same as server
- Port: same as server

## Where files go
Files are saved under `storage/<PATIENT_KEY>/` where `<PATIENT_KEY>` prefers the Polish PESEL when available (validated for checksum), otherwise uses `PatientID`, otherwise `UNKNOWN`.
Filenames are short and modality-prefixed, e.g., `CT1.2.840....dcm`, `RS1.2.840....dcm`, `RP1.2.840....dcm`, `RD1.2.840....dcm`.
If an identical SOPInstanceUID already exists anywhere under `storage/` (any patient folder), the server skips storing the duplicate and logs the event.

## Startup IPs
When the service starts, it logs the list of local IPv4 addresses you can use to connect (plus `127.0.0.1`).

## Changing server settings
Edit `config.yaml` or use CLI flags when starting the server:
- ae_title: RTSTORE
- bind: 0.0.0.0
- port: 11112
- storage_dir: ./storage
- log_file: ./logs/rt_store.log
- log_level: INFO
- enable_echo: true

Restart the service after changes.