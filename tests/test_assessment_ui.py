from fastapi.testclient import TestClient
import app.main as main
from app.models import Question
from app.engine import QuizEngine
import tempfile
from pathlib import Path
import app.db as db
tmp=tempfile.TemporaryDirectory()
db.DB_PATH=Path(tmp.name)/"test.db"
db.init_db()
client=TestClient(main.app)
client.cookies.set("token","assessment-test")
for mode in ("quiz","test"):
    for kind in ("single-choice","multiple-choice","true-false"):
        q=Question("q","Sample question",{"A":"One","B":"Two"},correct="A",domain="Hidden domain",objective="Hidden objective",question_type=kind)
        main.SESSIONS["assessment-test"]={"username":"alice","role":"user","engine":QuizEngine([q]),"quiz_mode":mode}
        main.SESSION_INDEX["assessment-test"]=0
        with main.get_conn() as conn:
            conn.execute("DELETE FROM active_attempts")
            main.attempt_state.create(conn,"alice","key",main.SESSIONS["assessment-test"])
        conn.close()
        r=client.get("/quiz-ui")
        assert r.status_code==200
        assert "<h1>"+mode.title()+"</h1>" in r.text
        assert "Hidden domain" not in r.text and "Hidden objective" not in r.text
        assert 'class="assessment-question"' in r.text
        assert ('type="checkbox" name="choice"' if kind=="multiple-choice" else 'type="radio" name="choice"') in r.text
print("PASS: assessment modes, choice controls, hidden metadata")
