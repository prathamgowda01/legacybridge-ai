# LegacyBridge AI

**AI-Driven Legacy Application Modernization Pipeline (COBOL / FORTRAN → Cloud-Native Go)**  
Built by **Team Doomex** for **CodeRed '26 × Unisys PS 01**.

## Live Deployed Prototype
- **Web App:** https://legacybridge-ai.onrender.com/
- *Note: Hosted on Render Free Tier — if the service is asleep, the first page load may take ~30–60 seconds to wake up.*

## How to Test (No Login Required)
1. Open https://legacybridge-ai.onrender.com/
2. Drag and drop or paste any legacy COBOL (`.cbl`/`.txt`) or FORTRAN (`.f90`/`.txt`) file into the workbench.
3. Click **Modernize & Verify** to run all 6 stages (Intake, Discovery, Parallel Go/SQL + Oracle Test Generation, Real Go Compilation, Self-Healing Equivalence Gate, and Audit Logging).
4. Click any business rule in the **Bi-Directional Traceability Matrix** to highlight matching Legacy & Go lines, or test custom JSON inputs in the **Live Compiled Go Binary Sandbox**.

## Key Capabilities
- **Intake & Hashing:** Auto-detects COBOL/FORTRAN source files and generates a SHA-256 baseline hash.
- **Multi-Agent Discovery:** Extracts structured business rules (`BR-001`–`BR-005`), module maps, and decimal/rounding risk hotspots.
- **Parallel Modernization:** Generates idiomatic Go microservices (`main.go`), relational SQL schemas (`schema.sql`), Dockerfiles, and GitHub Actions CI/CD pipelines alongside an 8-case boundary test suite powered by a deterministic Python reference oracle.
- **Real Go Build & Self-Healing Gate:** Compiles the generated Go binary (`go build`), executes differential equivalence tests, and auto-patches mismatches before approving output.
- **Bi-Directional Traceability & Audit Trail:** Links Legacy Lines ↔ Business Rules ↔ Go Functions ↔ Test Results, persisted in SQLite (`audit_trail.db`).

## Tech Stack
- **Backend:** Python 3.11, Flask, Gunicorn, `ThreadPoolExecutor`
- **AI Engine:** Google Gemini API (resilient model fallback + multi-key rotation)
- **Target Compiler & Runtime:** Go 1.22 (Dockerized container)
- **Storage & Deployment:** SQLite, Docker, Render Cloud

## Run Locally
**Prerequisites:** Python 3.11+ and Go 1.21+ installed.
```bash
git clone [https://github.com/prathamgowda01/legacybridge-ai.git](https://github.com/prathamgowda01/legacybridge-ai.git)
cd legacybridge-ai
pip install -r requirements.txt
# Create a .env file with: GEMINI_API_KEY=your_api_key
python app.py
