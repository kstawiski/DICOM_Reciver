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
Files are saved under `storage/<PESEL_or_PatientID>/<MODALITY>_<yyyymmdd>/` with timestamped filenames. If PatientID is missing, `UNKNOWN` is used.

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