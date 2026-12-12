---
name: deploy
description: Local Docker deployment to Cloud Run via cloud_deploy.bat. Use only when the user explicitly asks to deploy locally, build locally with Docker, or run cloud_deploy.bat.
---

1. Never try to start or run Docker Desktop yourself. If Docker is not running, always ask the user to start it.
2. Run `cloud_deploy.bat` using:

```powershell
powershell.exe -NoProfile -ExecutionPolicy Bypass -Command "Set-Location 'G:\projects\ForeignCards'; .\cloud_deploy.bat"
```
