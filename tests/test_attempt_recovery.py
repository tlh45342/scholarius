import tempfile
from pathlib import Path
from fastapi.testclient import TestClient
import app.main as main
import app.db as db
from app.models import Question
from app.engine import QuizEngine
with tempfile.TemporaryDirectory() as tmp:
    db.DB_PATH=Path(tmp)/"test.db"
    db.init_db()
    client=TestClient(main.app)
    client.cookies.set("token","old")
    main.SESSIONS["old"]={"username":"alice","role":"user"}
    questions=[Question(str(i),"Question text "+str(i),{"A":"Yes","B":"No"},correct="A") for i in range(2)]
    with db.get_conn() as conn:
        main.attempt_state.create(conn,"alice","key",{"engine":QuizEngine(questions),"quiz_id":"bank","quiz_mode":"test","selection_mode":"random","domain_counts":{},"selection_warnings":[]})
    conn.close()
    assert "Resume Unfinished Attempt" in client.get("/").text
    assert "Question 1 of 2" in client.get("/quiz-ui").text
    assert client.get("/results-ui",follow_redirects=False).headers["location"]=="/quiz-ui"
    data={"attempt_key":"key","qid":"0","choice":"A","marked":"true"}
    assert client.post("/answer",data=data,follow_redirects=False).status_code==303
    client.post("/answer",data=data,follow_redirects=False)
    main.SESSIONS.clear();main.SESSION_INDEX.clear()
    assert client.get("/quiz-ui",follow_redirects=False).headers["location"]=="/login?recovery=1"
    main.SESSIONS["new"]={"username":"alice","role":"user"}
    client.cookies.set("token","new")
    assert "Question 2 of 2" in client.get("/quiz-ui").text
    with db.get_conn() as conn:
        state=main.attempt_state.load(conn,"alice")
        assert state["engine"].answers=={"0":"A"} and state["engine"].marked=={"0"}
        assert conn.execute("SELECT COUNT(*) FROM attempts").fetchone()[0]==0
    conn.close()
    client.post("/answer",data={"attempt_key":"key","qid":"1","choice":"A"})
    client.get("/results-ui")
    with db.get_conn() as conn:
        assert conn.execute("SELECT COUNT(*) FROM attempts").fetchone()[0]==1
        assert conn.execute("SELECT COUNT(*) FROM active_attempts").fetchone()[0]==0
        assert conn.execute("SELECT score FROM attempts").fetchone()[0]==2
    conn.close()
print("PASS: checkpoint, stale submission, session loss, resume, atomic completion")
