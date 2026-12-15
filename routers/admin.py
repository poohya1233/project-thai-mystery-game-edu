import secrets
from typing import Optional
from fastapi import APIRouter, Depends, Header, HTTPException, status
from fastapi.responses import HTMLResponse
from pydantic import BaseModel
from sqlalchemy.orm import Session

# ปรับ import get_db และ verify_password ให้ตรงกับไฟล์ใน database/ และ routers/auth.py ของคุณ
from database.connection import get_db
from models.user import User
from models.role import Role
from models.game.question import Question  # หากรวมอยู่ใน models/game/__init__.py ให้ปรับ path ตามจริง
from models.game.stage import Stage

from services.security_service import verify_password

router = APIRouter(prefix="/admin", tags=["Admin Panel"])

# เก็บ session token ของ admin ใน memory (รีสตาร์ท server ต้อง login ใหม่)
ACTIVE_ADMIN_TOKENS: dict[str, int] = {}


# --- Schemas ---
class AdminLoginRequest(BaseModel):
    username: str
    password: str


class QuestionCreateUpdate(BaseModel):
    stage_id: int
    question_text: str
    option_a: str
    option_b: str
    option_c: str
    option_d: str
    correct_answer: str


class UserUpdateRequest(BaseModel):
    is_active: Optional[bool] = None
    role_id: Optional[int] = None


# --- Helper ตรวจรหัสผ่านและสิทธิ์ Admin ---
def verify_password_compat(plain_password: str, hashed_password: str) -> bool:
    try:
        from passlib.context import CryptContext
        pwd_context = CryptContext(schemes=["bcrypt"], deprecated="auto")
        if pwd_context.verify(plain_password, hashed_password):
            return True
    except Exception:
        pass
    import hashlib
    sha256_hash = hashlib.sha256(plain_password.encode()).hexdigest()
    return plain_password == hashed_password or sha256_hash == hashed_password


def get_current_admin(
    authorization: Optional[str] = Header(None),
    db: Session = Depends(get_db)
) -> User:
    if not authorization or not authorization.startswith("Bearer "):
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="กรุณาเข้าสู่ระบบ Admin")
    token = authorization.split(" ", 1)[1]
    user_id = ACTIVE_ADMIN_TOKENS.get(token)
    if not user_id:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Session หมดอายุ กรุณาเข้าสู่ระบบใหม่")

    user = db.query(User).filter(User.id == user_id).first()
    if not user or not user.is_active or not user.role or user.role.name != "admin":
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="บัญชีนี้ไม่มีสิทธิ์ Admin")
    return user


# --- 1. หน้าเว็บ UI (เข้าผ่าน /admin) ---
@router.get("", response_class=HTMLResponse, include_in_schema=False)
@router.get("/", response_class=HTMLResponse, include_in_schema=False)
def admin_ui_page():
    return ADMIN_HTML_TEMPLATE


# --- 2. Auth สำหรับ Admin ---
@router.post("/api/login")
def admin_login(payload: AdminLoginRequest, db: Session = Depends(get_db)):
    user = db.query(User).filter(User.username == payload.username).first()
    if not user or not verify_password(payload.password, user.password_hash):
        raise HTTPException(status_code=401, detail="ชื่อผู้ใช้หรือรหัสผ่านไม่ถูกต้อง")
    if not user.is_active:
        raise HTTPException(status_code=403, detail="บัญชีถูกระงับการใช้งาน")
    if not user.role or user.role.name != "admin":
        raise HTTPException(status_code=403, detail="เฉพาะบัญชีระดับ Admin เท่านั้นที่เข้าใช้งานได้")

    token = secrets.token_urlsafe(32)
    ACTIVE_ADMIN_TOKENS[token] = user.id
    return {"token": token, "username": user.username}


@router.post("/api/logout")
def admin_logout(authorization: Optional[str] = Header(None)):
    if authorization and authorization.startswith("Bearer "):
        token = authorization.split(" ", 1)[1]
        ACTIVE_ADMIN_TOKENS.pop(token, None)
    return {"message": "ออกจากระบบสำเร็จ"}


# --- 3. จัดการข้อคำถาม (Questions CRUD) ---
class QuestionAdminPayload(BaseModel):
    stage_id: int
    order_index: int = 1
    prompt: str
    choices: list[str]
    correct_answer: str
    explanation: Optional[str] = None
    points: int = 20


@router.get("/api/stages")
def list_stages(db: Session = Depends(get_db), _: User = Depends(get_current_admin)):
    stages = db.query(Stage).order_by(Stage.id.asc()).all()
    return [
        {
            "id": s.id,
            "title": getattr(s, "title", None) or getattr(s, "name", None) or f"ด่านที่ {s.id}",
        }
        for s in stages
    ]


@router.get("/api/questions")
def list_questions(db: Session = Depends(get_db), _: User = Depends(get_current_admin)):
    questions = db.query(Question).order_by(Question.stage_id.asc(), Question.order_index.asc(), Question.id.asc()).all()
    return [
        {
            "id": q.id,
            "stage_id": q.stage_id,
            "order_index": q.order_index,
            "prompt": q.prompt,
            "choices": q.choices or [],
            "correct_answer": q.correct_answer,
            "explanation": q.explanation or "",
            "points": q.points,
        }
        for q in questions
    ]


@router.post("/api/questions")
def create_question(payload: QuestionAdminPayload, db: Session = Depends(get_db), _: User = Depends(get_current_admin)):
    cleaned_choices = [c.strip() for c in payload.choices if c and c.strip()]
    if len(cleaned_choices) < 2:
        raise HTTPException(status_code=400, detail="ต้องมีตัวเลือกอย่างน้อย 2 ตัวเลือก")

    new_q = Question(
        stage_id=payload.stage_id,
        order_index=payload.order_index,
        prompt=payload.prompt,
        choices=cleaned_choices,
        correct_answer=payload.correct_answer,
        explanation=payload.explanation or None,
        points=payload.points,
    )
    db.add(new_q)
    db.commit()
    db.refresh(new_q)
    return {"message": "เพิ่มคำถามสำเร็จ", "id": new_q.id}


@router.put("/api/questions/{question_id}")
def update_question(
    question_id: int,
    payload: QuestionAdminPayload,
    db: Session = Depends(get_db),
    _: User = Depends(get_current_admin),
):
    q = db.query(Question).filter(Question.id == question_id).first()
    if not q:
        raise HTTPException(status_code=404, detail="ไม่พบข้อคำถาม")

    cleaned_choices = [c.strip() for c in payload.choices if c and c.strip()]
    if len(cleaned_choices) < 2:
        raise HTTPException(status_code=400, detail="ต้องมีตัวเลือกอย่างน้อย 2 ตัวเลือก")

    q.stage_id = payload.stage_id
    q.order_index = payload.order_index
    q.prompt = payload.prompt
    q.choices = cleaned_choices
    q.correct_answer = payload.correct_answer
    q.explanation = payload.explanation or None
    q.points = payload.points
    db.commit()
    return {"message": "แก้ไขคำถามสำเร็จ"}


@router.delete("/api/questions/{question_id}")
def delete_question(question_id: int, db: Session = Depends(get_db), _: User = Depends(get_current_admin)):
    q = db.query(Question).filter(Question.id == question_id).first()
    if not q:
        raise HTTPException(status_code=404, detail="ไม่พบข้อคำถาม")
    db.delete(q)
    db.commit()
    return {"message": "ลบคำถามสำเร็จ"}



ADMIN_HTML_TEMPLATE = """<!DOCTYPE html>
<html lang="th">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0">
<title>อักขราผจญภัย - Admin Panel</title>
<style>
  :root { --bg: #0f172a; --card: #1e293b; --text: #f8fafc; --muted: #94a3b8; --primary: #3b82f6; --danger: #ef4444; --success: #22c55e; --border: #334155; }
  * { box-sizing: border-box; font-family: system-ui, -apple-system, sans-serif; }
  body { margin: 0; background: var(--bg); color: var(--text); }
  .hidden { display: none !important; }
  .login-wrap { min-height: 100vh; display: flex; align-items: center; justify-content: center; padding: 1rem; }
  .login-box { background: var(--card); padding: 2rem; border-radius: 12px; width: 100%; max-width: 380px; border: 1px solid var(--border); }
  .login-box h2 { margin-top: 0; text-align: center; }
  input, select, textarea { width: 100%; padding: 0.65rem; margin-top: 0.35rem; margin-bottom: 1rem; border-radius: 8px; border: 1px solid var(--border); background: #0f172a; color: var(--text); }
  button { padding: 0.6rem 1rem; border: none; border-radius: 8px; cursor: pointer; font-weight: 600; color: white; background: var(--primary); }
  button:hover { opacity: 0.9; }
  .btn-danger { background: var(--danger); }
  .btn-success { background: var(--success); }
  .btn-sm { padding: 0.35rem 0.65rem; font-size: 0.85rem; margin-right: 0.25rem; }
  header { background: var(--card); padding: 1rem 2rem; border-bottom: 1px solid var(--border); display: flex; justify-content: space-between; align-items: center; }
  .container { max-width: 1150px; margin: 1.5rem auto; padding: 0 1rem; }
  .tabs { display: flex; gap: 0.5rem; margin-bottom: 1.5rem; }
  .tab-btn { background: var(--card); border: 1px solid var(--border); color: var(--muted); }
  .tab-btn.active { background: var(--primary); color: white; border-color: var(--primary); }
  .card { background: var(--card); padding: 1.25rem; border-radius: 12px; border: 1px solid var(--border); margin-bottom: 1.5rem; overflow-x: auto; }
  table { width: 100%; border-collapse: collapse; font-size: 0.9rem; }
  th, td { text-align: left; padding: 0.7rem; border-bottom: 1px solid var(--border); vertical-align: top; }
  th { color: var(--muted); }
  .grid-2 { display: grid; grid-template-columns: 1fr 1fr; gap: 0.75rem; }
  .grid-3 { display: grid; grid-template-columns: 1fr 1fr 1fr; gap: 0.75rem; }
  .badge { padding: 0.2rem 0.5rem; border-radius: 99px; font-size: 0.78rem; font-weight: 600; }
  .badge-admin { background: #7c3aed; }
  .badge-user { background: #334155; }
  .badge-active { background: #15803d; }
  .badge-ban { background: #b91c1c; }
  .error-msg { color: #f87171; font-size: 0.9rem; margin-bottom: 0.75rem; text-align: center; }
  .hint { color: var(--muted); font-size: 0.8rem; margin-top: -0.7rem; margin-bottom: 1rem; }
</style>
</head>
<body>

<div id="login-view" class="login-wrap">
  <div class="login-box">
    <h2>Admin Login</h2>
    <p style="text-align:center;color:var(--muted);font-size:0.9rem;">ระบบจัดการฐานข้อมูล อักขราผจญภัย</p>
    <div id="login-error" class="error-msg"></div>
    <label>ชื่อผู้ใช้ (Admin)</label>
    <input type="text" id="login-username" placeholder="username">
    <label>รหัสผ่าน</label>
    <input type="password" id="login-password" placeholder="password">
    <button style="width:100%" onclick="login()">เข้าสู่ระบบ</button>
  </div>
</div>

<div id="dashboard-view" class="hidden">
  <header>
    <div><strong>อักขราผจญภัย</strong> | Admin Console</div>
    <div>
      <span id="admin-name" style="margin-right:1rem;color:var(--muted);"></span>
      <button class="btn-danger btn-sm" onclick="logout()">ออกจากระบบ</button>
    </div>
  </header>

  <div class="container">
    <div class="tabs">
      <button id="tab-questions" class="tab-btn active" onclick="switchTab('questions')">จัดการข้อคำถาม</button>
      <button id="tab-users" class="tab-btn" onclick="switchTab('users')">จัดการผู้ใช้งาน (Users)</button>
    </div>

    <div id="panel-questions">
      <div class="card">
        <h3 id="q-form-title" style="margin-top:0;">เพิ่มข้อคำถามใหม่</h3>
        <input type="hidden" id="q-id">
        <div class="grid-3">
          <div>
            <label>ด่าน (Stage)</label>
            <select id="q-stage"></select>
          </div>
          <div>
            <label>ลำดับข้อ (order_index)</label>
            <input type="number" id="q-order" value="1" min="1">
          </div>
          <div>
            <label>คะแนน (points)</label>
            <input type="number" id="q-points" value="20" min="1">
          </div>
        </div>

        <label>โจทย์คำถาม (prompt)</label>
        <input type="text" id="q-prompt" placeholder="เช่น คำใดสะกดด้วย แม่ กก">

        <label>ตัวเลือก (choices — ใส่ทีละบรรทัด หรือคั่นด้วยจุลภาค ,)</label>
        <textarea id="q-choices" rows="4" placeholder="สุนัข&#10;แมว&#10;นก&#10;ปลา"></textarea>
        <div class="hint">ระบบจะเก็บเป็น JSON array อัตโนมัติ เช่น ["สุนัข","แมว","นก","ปลา"]</div>

        <div class="grid-2">
          <div>
            <label>คำตอบที่ถูกต้อง (correct_answer)</label>
            <input type="text" id="q-correct" placeholder="ระบุข้อความให้ตรงกับตัวเลือก">
          </div>
          <div>
            <label>คำอธิบายเฉลย (explanation — ไม่บังคับ)</label>
            <input type="text" id="q-explanation" placeholder="เช่น สุนัข มี ข เป็นตัวสะกดในมาตราแม่ กก">
          </div>
        </div>

        <button class="btn-success" onclick="saveQuestion()">บันทึกคำถาม</button>
        <button id="q-cancel-btn" class="hidden" style="background:#475569;" onclick="resetQForm()">ยกเลิกการแก้ไข</button>
      </div>

      <div class="card">
        <h3 style="margin-top:0;">รายการข้อคำถามทั้งหมด</h3>
        <table>
          <thead>
            <tr>
              <th>ID</th>
              <th>Stage / ข้อที่</th>
              <th>โจทย์ (prompt)</th>
              <th>ตัวเลือก (choices)</th>
              <th>เฉลย</th>
              <th>คะแนน</th>
              <th>จัดการ</th>
            </tr>
          </thead>
          <tbody id="questions-tbody"></tbody>
        </table>
      </div>
    </div>

    <div id="panel-users" class="hidden">
      <div class="card">
        <h3 style="margin-top:0;">รายชื่อบัญชีผู้ใช้งานทั้งหมด</h3>
        <table>
          <thead>
            <tr><th>ID</th><th>Username</th><th>Email</th><th>สิทธิ์ (Role)</th><th>สถานะ</th><th>จัดการ</th></tr>
          </thead>
          <tbody id="users-tbody"></tbody>
        </table>
      </div>
    </div>
  </div>
</div>

<script>
const API_BASE = "/admin/api";
let token = localStorage.getItem("admin_token") || "";
let questionsCache = [];

function authHeaders() {
  return { "Content-Type": "application/json", "Authorization": "Bearer " + token };
}

function parseChoicesInput(rawText) {
  return rawText
    .split(/\\n|,/)
    .map(s => s.trim())
    .filter(Boolean);
}

async function login() {
  const username = document.getElementById("login-username").value.trim();
  const password = document.getElementById("login-password").value;
  const errEl = document.getElementById("login-error");
  errEl.textContent = "";

  const res = await fetch(API_BASE + "/login", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ username, password })
  });
  const data = await res.json();
  if (!res.ok) {
    errEl.textContent = data.detail || "เข้าสู่ระบบไม่สำเร็จ";
    return;
  }
  token = data.token;
  localStorage.setItem("admin_token", token);
  localStorage.setItem("admin_user", data.username);
  initDashboard();
}

async function logout() {
  await fetch(API_BASE + "/logout", { method: "POST", headers: authHeaders() });
  localStorage.removeItem("admin_token");
  token = "";
  document.getElementById("dashboard-view").classList.add("hidden");
  document.getElementById("login-view").classList.remove("hidden");
}

async function initDashboard() {
  document.getElementById("login-view").classList.add("hidden");
  document.getElementById("dashboard-view").classList.remove("hidden");
  document.getElementById("admin-name").textContent = "Admin: " + (localStorage.getItem("admin_user") || "");
  await loadStages();
  await loadQuestions();
  await loadUsers();
}

function switchTab(tab) {
  document.getElementById("panel-questions").classList.toggle("hidden", tab !== "questions");
  document.getElementById("panel-users").classList.toggle("hidden", tab !== "users");
  document.getElementById("tab-questions").classList.toggle("active", tab === "questions");
  document.getElementById("tab-users").classList.toggle("active", tab === "users");
}

async function loadStages() {
  const res = await fetch(API_BASE + "/stages", { headers: authHeaders() });
  if (res.status === 401 || res.status === 403) return logout();
  const stages = await res.json();
  const sel = document.getElementById("q-stage");
  sel.innerHTML = stages.map(s => `<option value="${s.id}">Stage ${s.id}: ${s.title}</option>`).join("");
}

async function loadQuestions() {
  const res = await fetch(API_BASE + "/questions", { headers: authHeaders() });
  if (!res.ok) return;
  questionsCache = await res.json();
  const tbody = document.getElementById("questions-tbody");
  tbody.innerHTML = questionsCache.map(q => `
    <tr>
      <td>${q.id}</td>
      <td>Stage ${q.stage_id} (#${q.order_index})</td>
      <td>${q.prompt}${q.explanation ? `<br><small style="color:var(--muted)">คำอธิบาย: ${q.explanation}</small>` : ""}</td>
      <td>${(q.choices || []).map((c, idx) => `${idx + 1}. ${c}`).join("<br>")}</td>
      <td><strong>${q.correct_answer}</strong></td>
      <td>${q.points}</td>
      <td>
        <button class="btn-sm" onclick="editQuestionById(${q.id})">แก้ไข</button>
        <button class="btn-danger btn-sm" onclick="deleteQuestion(${q.id})">ลบ</button>
      </td>
    </tr>
  `).join("");
}

function editQuestionById(id) {
  const q = questionsCache.find(item => item.id === id);
  if (!q) return;
  document.getElementById("q-form-title").textContent = "แก้ไขข้อคำถาม ID: " + q.id;
  document.getElementById("q-id").value = q.id;
  document.getElementById("q-stage").value = q.stage_id;
  document.getElementById("q-order").value = q.order_index || 1;
  document.getElementById("q-points").value = q.points || 20;
  document.getElementById("q-prompt").value = q.prompt || "";
  document.getElementById("q-choices").value = (q.choices || []).join("\\n");
  document.getElementById("q-correct").value = q.correct_answer || "";
  document.getElementById("q-explanation").value = q.explanation || "";
  document.getElementById("q-cancel-btn").classList.remove("hidden");
  window.scrollTo({ top: 0, behavior: "smooth" });
}

function resetQForm() {
  document.getElementById("q-form-title").textContent = "เพิ่มข้อคำถามใหม่";
  document.getElementById("q-id").value = "";
  document.getElementById("q-order").value = "1";
  document.getElementById("q-points").value = "20";
  ["q-prompt","q-choices","q-correct","q-explanation"].forEach(id => document.getElementById(id).value = "");
  document.getElementById("q-cancel-btn").classList.add("hidden");
}

async function saveQuestion() {
  const id = document.getElementById("q-id").value;
  const payload = {
    stage_id: parseInt(document.getElementById("q-stage").value),
    order_index: parseInt(document.getElementById("q-order").value) || 1,
    points: parseInt(document.getElementById("q-points").value) || 20,
    prompt: document.getElementById("q-prompt").value.trim(),
    choices: parseChoicesInput(document.getElementById("q-choices").value),
    correct_answer: document.getElementById("q-correct").value.trim(),
    explanation: document.getElementById("q-explanation").value.trim() || null,
  };
  const url = id ? `${API_BASE}/questions/${id}` : `${API_BASE}/questions`;
  const method = id ? "PUT" : "POST";
  const res = await fetch(url, { method, headers: authHeaders(), body: JSON.stringify(payload) });
  const data = await res.json();
  if (res.ok) {
    resetQForm();
    loadQuestions();
  } else {
    alert(data.detail || "บันทึกไม่สำเร็จ กรุณาตรวจสอบข้อมูล");
  }
}

async function deleteQuestion(id) {
  if (!confirm("ยืนยันการลบคำถาม ID: " + id + " ?")) return;
  const res = await fetch(`${API_BASE}/questions/${id}`, { method: "DELETE", headers: authHeaders() });
  if (res.ok) loadQuestions();
}

async function loadUsers() {
  const res = await fetch(API_BASE + "/users", { headers: authHeaders() });
  if (!res.ok) return;
  const users = await res.json();
  const tbody = document.getElementById("users-tbody");
  tbody.innerHTML = users.map(u => `
    <tr>
      <td>${u.id}</td>
      <td>${u.username}</td>
      <td>${u.email}</td>
      <td><span class="badge ${u.role_name === 'admin' ? 'badge-admin' : 'badge-user'}">${u.role_name}</span></td>
      <td><span class="badge ${u.is_active ? 'badge-active' : 'badge-ban'}">${u.is_active ? 'ปกติ' : 'ถูกระงับ'}</span></td>
      <td>
        <button class="btn-sm" onclick="toggleRole(${u.id}, ${u.role_id})">สลับสิทธิ์</button>
        <button class="btn-sm" style="background:#d97706;" onclick="toggleActive(${u.id}, ${!u.is_active})">${u.is_active ? 'ระงับ' : 'ปลดระงับ'}</button>
        <button class="btn-danger btn-sm" onclick="deleteUser(${u.id}, '${u.username}')">ลบ</button>
      </td>
    </tr>
  `).join("");
}

async function toggleRole(userId, currentRoleId) {
  const newRole = currentRoleId === 2 ? 1 : 2;
  const res = await fetch(`${API_BASE}/users/${userId}`, {
    method: "PATCH", headers: authHeaders(), body: JSON.stringify({ role_id: newRole })
  });
  if (res.ok) loadUsers();
}

async function toggleActive(userId, newStatus) {
  const res = await fetch(`${API_BASE}/users/${userId}`, {
    method: "PATCH", headers: authHeaders(), body: JSON.stringify({ is_active: newStatus })
  });
  const data = await res.json();
  if (res.ok) loadUsers(); else alert(data.detail);
}

async function deleteUser(userId, username) {
  if (!confirm(`ยืนยันการลบบัญชี "${username}" ?`)) return;
  const res = await fetch(`${API_BASE}/users/${userId}`, { method: "DELETE", headers: authHeaders() });
  const data = await res.json();
  if (res.ok) loadUsers(); else alert(data.detail);
}

if (token) initDashboard();
</script>
</body>
</html>
"""