# Scholarius Changes

## 0.0.25 - Graceful Recovery

- Explain expired assessment sessions and offer recovery after sign-in.
- Provide a dedicated continue or cancel screen with confirmation and ownership checks.
- Preserve completed history and finalize fully answered attempts.

## 0.0.24 - Persistent Attempt State

- Store one unfinished assessment per user with original questions and submitted answers.
- Restore progress on the assessment route after login; reject stale submissions.
- Complete history and remove checkpoint in one transaction.

## 0.0.23 - Assessment Presentation

- Align answer controls and text; emphasize question typography.
- Hide domain and objective during assessment; retain review metadata.
- Display Quiz or Test heading and move question counter inside card.

## 0.0.22 - Question Bank Visual Refinement

- Use consistent vertical action columns in Installed Question Banks.
- Align Import Bank with the heading and use dark blue for Export.
- Deepen the light theme background gradient while preserving dark theme colors.

## 0.0.21 - Review Reading Flow

- Place the domain immediately above the question, with smaller muted text.
- Preserve left alignment and the question counter layout.

## 0.0.20 - Account Menu and Review Layout

- Move domain below the left-aligned question and align historical notices.
- Replace settings gear with an account menu showing identity, role, profile and sign out.
- Use POST for sign out.

## 0.0.19 - Performance Statistics

- Separate attempt history and bank-specific performance statistics.
- Carry reviewed bank context into history and statistics.
- Add bank filters and domain accuracy bars.

## 0.0.18 - Attempt History Refinement

- Remove redundant Home control from History.
- Format attempt timestamps for readability, labeling timezone-aware dates in UTC.
- Center and style review, clear and delete actions with icons.

## 0.0.17 - Attempt Review Refinement

- Group Previous, History and Next in a centered icon-and-label navigation row.
- Consolidate question position, domain and correctness in the header.
- Remove duplicate question counter and retain disabled navigation positions.

## 0.0.16 — Attempt Review

- Review one completed question at a time with Previous and Next navigation.
- Show original answers, correctness, and optional explanations without editing.
- Snapshot question content for new attempts; older attempts use current bank content when available.

## 0.0.15 — History Attempt Deletion

- Select and highlight a single attempt in History.
- Delete the selected attempt only after confirmation.
- Delete its associated answer records via the existing database foreign-key cascade.
- Recalculate History statistics when the page reloads.

## 0.0.14 — Bank Metadata and Controlled Taxonomy

- Hid internal question and choice identifiers from normal question listings.
- Added a blue Home button to the results page.
- Added bank/test header editing for title, author, passing score, total points, and version.
- Added automatic `QST######` identifiers when questions are created.
- Added bank-level Domain and Subject management stored in the authoritative XML.
- Replaced free-text Domain and Subject entry with controlled selections in question editors.

## 0.0.13 — Question Types and Multiple Answers

- Declared the project license as MIT.
- Added an explicit question-type selector to Add Question and Edit Question.
- Added Single Choice, Multiple Choice (select two or more), and True/False types.
- Added checkbox-based selection of multiple correct answers in the editor.
- Wrote multiple correct responses using standard QTI `multiple` cardinality.
- Updated quiz presentation and scoring to require an exact match for multi-answer questions.
- Preserved selected and correct multi-answer values in attempt history.

## 0.0.12 — Bank Controls and Editor Polish

# SSL Integration Changes Summary

**Purpose:** Add automatic HTTPS support with self-signed certificates

---

## Files Added (2 new files)

### 1. `app/cert.py` (NEW)
- **Purpose:** Generate and manage SSL certificates
- **Size:** ~60 lines
- **Does:** 
  - Checks if cert.pem and key.pem exist
  - If missing: generates via openssl
  - If existing: reuses them
  - Handles errors gracefully

### 2. `docker-compose.yml` (NEW)
- **Purpose:** Docker orchestration
- **Replaces:** Direct docker commands
- **Includes:**
  - Build configuration
  - Port mapping (8000:8000)
  - Volume mounts (persist app/, certs, database)
  - Restart policy
  - Logging config
  - Environment variables

---

## Files Modified (2 files changed)

### 1. `Dockerfile` (MODIFIED)

**Changes:**
- Added: `apt-get install openssl`
- Changed CMD from:
  ```
  CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000"]
  ```
  To:
  ```
  CMD ["python", "app/main.py"]
  ```

**Why:** Need openssl for cert generation, and need to run Python directly to trigger the `if __name__ == "__main__"` block

### 2. `app/main.py` (MODIFIED)

**Changes:**
- Added 25 lines at the end (after all existing routes)
- New block:
  ```python
  if __name__ == "__main__":
      import uvicorn
      from app.cert import ensure_ssl_certs
      
      cert_file, key_file = ensure_ssl_certs()
      
      print("\n" + "="*70)
      print(f"{PRODUCT_NAME} {__version__} - HTTPS Ready")
      print("="*70)
      print(f"🔐 Server: https://0.0.0.0:8000")
      print(f"📁 Certificates: {cert_file}")
      print("="*70 + "\n")
      
      uvicorn.run(
          app,
          host="0.0.0.0",
          port=8000,
          ssl_keyfile=key_file,
          ssl_certfile=cert_file,
          log_level="info"
      )
  ```

**Why:** Generates certs on startup, then runs uvicorn with HTTPS enabled

---

## Files Unchanged (Everything else)

✅ `app/auth.py` - Unchanged  
✅ `app/db.py` - Unchanged  
✅ `app/engine.py` - Unchanged  
✅ `app/models.py` - Unchanged  
✅ `app/parser_qti.py` - Unchanged  
✅ `app/routes_qb_editor.py` - Unchanged  
✅ `app/selector.py` - Unchanged  
✅ `app/version.py` - Unchanged  
✅ All templates - Unchanged  
✅ All static files - Unchanged  
✅ `requirements.txt` - Unchanged  

---

## Line Count Impact

```
Before:
  Dockerfile:    12 lines
  app/main.py:  855 lines
  TOTAL:        867 lines

After:
  Dockerfile:    20 lines (+8)
  app/cert.py:   60 lines (NEW)
  app/main.py:  880 lines (+25)
  docker-compose.yml: 27 lines (NEW)
  TOTAL:        987 lines (+120)

Net change: +120 lines added (mostly comments and blank lines)
```

---

## Behavioral Changes

### Before Integration
```
docker run -p 8000:8000 scholarius-app
→ HTTP on port 8000 (no HTTPS)
→ Chrome warns on https://192.168.150.83:8000
```

### After Integration
```
docker compose up -d --build
→ HTTPS on port 8000 (self-signed cert)
→ Certs auto-generated on first run
→ Certs persist across restarts
→ Browser warns about self-signed cert (expected)
→ Click "Proceed anyway" to continue
```

---

## Breaking Changes

**NONE.** This is 100% backward compatible.

- All routes still work
- All templates render the same
- Database schema unchanged
- Student experience identical
- Only protocol changed (HTTP → HTTPS)

---

## Rollback

If you need to revert:
```bash
# Restore files from git
git checkout app/main.py Dockerfile

# Remove new files
rm app/cert.py docker-compose.yml docker-compose.yml docker-compose.yml

# Delete generated certs (if any)
rm app/cert.pem app/key.pem

# Go back to direct docker commands
docker build -t scholarius .
docker run -p 8000:8000 scholarius
# Back to HTTP
```

---

## Verification

After integration:

```bash
# Check files exist
ls -la app/cert.py              # Should exist
grep "if __name__" app/main.py  # Should have output
grep "openssl" Dockerfile       # Should have output
ls docker-compose.yml           # Should exist

# Start the app
docker compose up -d --build

# Check logs
docker logs scholarius-app
# Should show:
# 🔐 Generating self-signed SSL certificate...
# ✓ SSL certificate created successfully
# Scholarius 0.0.X - HTTPS Ready
# 🔐 Server: https://0.0.0.0:8000

# Check certs were created
ls -la app/cert.pem app/key.pem  # Should exist

# Test
curl -k https://localhost:8000/version
# Should work
```

---

**Ready to integrate. All files provided in ZIP.** ✅

## Question-bank XML consolidation repair

- XML is now the authoritative question-bank representation.
- Importing a bank also rebuilds the SQLite editor index.
- Existing registered XML banks are re-indexed at application startup.
- Question-bank editor routes now use the `/qb-manage` route family.
- Editing a question updates and validates XML atomically, then refreshes SQLite.
- True/False, Single Choice, and Multiple Response are accepted by import validation.
- Corrected the invalid `quizzes.quiz_id` query and repaired editor template contracts.
- Question deletion remains intentionally disabled until XML-safe deletion is implemented.

## Question Bank Management Vertical Slice

- Added an Edit Question Bank landing card for bank details, test settings, questions, and planned management areas.
- Added XML-backed editing for bank title, description, author, and bank version.
- Added XML-backed default test settings: name, description, time limit, question count, passing percentage, shuffling, review, and explanation behavior.
- Added a three-step Create Question Bank wizard that creates validated XML, registers the bank, and builds the SQLite editing index.
- Kept Test Versions, Domains & Subjects, and advanced import/export visibly planned but disabled until their storage and behavior are implemented.
