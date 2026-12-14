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
    with db.get_conn() as conn:
        for user in ("alice","bob"):
            conn.execute("INSERT INTO users(username,password) VALUES (?,?)",(user,main.hash_password("test-password")))
            main.attempt_state.create(conn,user,user+"-key",{"engine":QuizEngine([Question("q","Sample",{"A":"Yes","B":"No"},correct="A")]),"quiz_id":"bank","quiz_mode":"quiz"})
    conn.close()
    client=TestClient(main.app)
    assert client.get("/quiz-ui",follow_redirects=False).headers["location"]=="/login?recovery=1"
    assert "Your session has ended" in client.get("/login?recovery=1").text
    assert "recovery=1" in client.post("/auth/login",data={"username":"alice","password":"wrong","recovery":"1"},follow_redirects=False).headers["location"]
    assert client.post("/auth/login",data={"username":"alice","password":"test-password","recovery":"1"},follow_redirects=False).headers["location"]=="/attempt/recovery"
    assert "Continue Quiz" in client.get("/attempt/recovery").text
    assert "Confirm cancellation" in client.get("/attempt/recovery?confirm=1").text
    client.post("/attempt/cancel",data={"attempt_key":"bob-key"},follow_redirects=False)
    assert "Continue Quiz" in client.get("/attempt/recovery").text
    assert client.post("/attempt/cancel",data={"attempt_key":"alice-key"},follow_redirects=False).headers["location"]=="/"
    with db.get_conn() as conn:
        assert main.attempt_state.load(conn,"alice") is None
        assert main.attempt_state.load(conn,"bob") is not None
        assert conn.execute("SELECT COUNT(*) FROM attempts").fetchone()[0]==0
    conn.close()
print("PASS: expired login, authentication, recovery, confirmation, cancellation and ownership")
