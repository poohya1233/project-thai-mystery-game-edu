import secrets
from typing import Optional

from fastapi import APIRouter, Depends, Header, HTTPException, status
from fastapi.responses import HTMLResponse
from pydantic import BaseModel, Field
from sqlalchemy import text
from sqlalchemy.orm import Session, joinedload

from database.connection import engine, get_db
from models.game.chapter import Chapter
from models.game.question import Question
from models.game.stage import Stage
from models.role import Role
from models.user import User
from services.security_service import hash_password, verify_password

router = APIRouter(prefix="/admin", tags=["Admin Panel"])

ACTIVE_ADMIN_TOKENS: dict[str, int] = {}
_SCHEMA_CHECKED = False

VALID_QUESTION_TYPES = {
    "multiple_choice",  # เลือกตัวเลือก (ปรนัย)
    "fill_blank",       # เติมคำในช่องว่าง
    "word_order",       # เรียงพยางค์ / เรียงคำเป็นประโยค
    "typing",           # สะกดคำ / พิมพ์ตอบ
}

DEFAULT_CHAPTERS = [
    (1, "บทที่ 1 พยางค์และคำ", "ร่วมเดินทางเริ่มต้นกับพญานาคน้อยในอาณาจักรไทยอักขรานคร เรียนรู้โครงสร้างพยางค์และคำ"),
    (2, "บทที่ 2 มาตราตัวสะกด", "ฝ่าหมอกปริศนาและฝึกแยกแยะมาตราตัวสะกดให้แม่นยำก่อนมุ่งหน้าสู่โรงเรียน"),
    (3, "บทที่ 3 การผันอักษร", "ไขรหัสเสียงวรรณยุกต์และฝึกผันอักษรสูง กลาง ต่ำ ผ่านบททดสอบในแต่ละด่าน"),
    (4, "บทที่ 4 ชนิดคำ", "สำรวจเส้นทางแห่งถ้อยคำและจำแนกชนิดคำเพื่อสะสมพลังเปิดหนังสือวิเศษ"),
    (5, "บทที่ 5 ประโยค", "บททดสอบสุดท้ายก่อนเปิดหนังสือวิเศษสลายหมอกและฟื้นฟูความสงบให้อาณาจักร"),
]


# --- Schemas ---
class AdminLoginRequest(BaseModel):
    username: str
    password: str


class QuestionAdminPayload(BaseModel):
    stage_id: int
    order_index: int = 1
    question_type: str = "multiple_choice"
    prompt: str
    choices: list[str]
    correct_answer: str
    explanation: Optional[str] = None
    points: int = 20


class ChapterUpdatePayload(BaseModel):
    title: str
    description: Optional[str] = None
    intro_3d_scene_key: Optional[str] = None
    intro_3d_duration_sec: Optional[int] = None
    is_active: bool = True


class StageCreateUpdatePayload(BaseModel):
    chapter_id: int
    stage_number: int = Field(..., ge=1, le=10)
    title: str
    instruction: Optional[str] = None
    reward_score: int = 100
    is_active: bool = True


class UserCreatePayload(BaseModel):
    username: str
    email: Optional[str] = None
    password: str
    role_id: int = 1
    is_active: bool = True


class UserUpdateRequest(BaseModel):
    is_active: Optional[bool] = None
    role_id: Optional[int] = None
    email: Optional[str] = None
    new_password: Optional[str] = None


# --- Database Migration & Seed Helper ---
def ensure_admin_schema_and_defaults(db: Session) -> None:
    global _SCHEMA_CHECKED
    if not _SCHEMA_CHECKED:
        with engine.begin() as conn:
            conn.execute(
                text(
                    "ALTER TABLE questions ADD COLUMN IF NOT EXISTS "
                    "question_type VARCHAR(30) NOT NULL DEFAULT 'multiple_choice'"
                )
            )
        _SCHEMA_CHECKED = True

    if db.query(Role).count() == 0:
        db.add_all(
            [
                Role(id=1, name="user", description="ผู้เล่นทั่วไป"),
                Role(id=2, name="admin", description="ผู้ดูแลระบบ"),
            ]
        )
        db.commit()

    existing_nums = {row[0] for row in db.query(Chapter.chapter_number).all()}
    added = False
    for chap_num, title, desc in DEFAULT_CHAPTERS:
        if chap_num not in existing_nums:
            db.add(
                Chapter(
                    chapter_number=chap_num,
                    title=title,
                    description=desc,
                    intro_3d_scene_key=f"chapter_{chap_num}_intro",
                    intro_3d_duration_sec=15,
                    is_active=True,
                )
            )
            added = True
    if added:
        db.commit()


def get_question_type_map(db: Session) -> dict[int, str]:
    ensure_admin_schema_and_defaults(db)
    rows = db.execute(text("SELECT id, question_type FROM questions")).fetchall()
    return {row[0]: (row[1] or "multiple_choice") for row in rows}


def get_current_admin(
    authorization: Optional[str] = Header(None),
    db: Session = Depends(get_db),
) -> User:
    if not authorization or not authorization.startswith("Bearer "):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="กรุณาเข้าสู่ระบบ Admin",
        )
    token = authorization.split(" ", 1)[1]
    user_id = ACTIVE_ADMIN_TOKENS.get(token)
    if not user_id:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Session หมดอายุ กรุณาเข้าสู่ระบบใหม่",
        )

    user = (
        db.query(User)
        .options(joinedload(User.role))
        .filter(User.id == user_id)
        .first()
    )
    if not user or not user.is_active or not user.role or user.role.name != "admin":
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="บัญชีนี้ไม่มีสิทธิ์ Admin",
        )
    return user


# --- 1. หน้าเว็บ UI (เข้าผ่าน /admin) ---
@router.get("", response_class=HTMLResponse, include_in_schema=False)
@router.get("/", response_class=HTMLResponse, include_in_schema=False)
def admin_ui_page():
    return ADMIN_HTML_TEMPLATE


# --- 2. Auth สำหรับ Admin ---
@router.post("/api/login")
def admin_login(payload: AdminLoginRequest, db: Session = Depends(get_db)):
    ensure_admin_schema_and_defaults(db)
    user = (
        db.query(User)
        .options(joinedload(User.role))
        .filter(User.username == payload.username)
        .first()
    )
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


# --- 3. จัดการบทเรียนและด่าน (5 บท / บทละ 5-10 ด่าน) ---
@router.get("/api/chapters")
def list_chapters(db: Session = Depends(get_db), _: User = Depends(get_current_admin)):
    ensure_admin_schema_and_defaults(db)
    chapters = (
        db.query(Chapter)
        .options(joinedload(Chapter.stages))
        .order_by(Chapter.chapter_number.asc())
        .all()
    )
    return [
        {
            "id": c.id,
            "chapter_number": c.chapter_number,
            "title": c.title,
            "description": c.description or "",
            "intro_3d_scene_key": c.intro_3d_scene_key or "",
            "intro_3d_duration_sec": c.intro_3d_duration_sec,
            "is_active": c.is_active,
            "stage_count": len(c.stages or []),
        }
        for c in chapters
    ]


@router.put("/api/chapters/{chapter_id}")
def update_chapter(
    chapter_id: int,
    payload: ChapterUpdatePayload,
    db: Session = Depends(get_db),
    _: User = Depends(get_current_admin),
):
    chapter = db.query(Chapter).filter(Chapter.id == chapter_id).first()
    if not chapter:
        raise HTTPException(status_code=404, detail="ไม่พบบทเรียน")

    chapter.title = payload.title.strip()
    chapter.description = payload.description.strip() if payload.description else None
    chapter.intro_3d_scene_key = (
        payload.intro_3d_scene_key.strip() if payload.intro_3d_scene_key else None
    )
    chapter.intro_3d_duration_sec = payload.intro_3d_duration_sec
    chapter.is_active = payload.is_active
    db.commit()
    return {"message": "อัปเดตข้อมูลบทเรียนสำเร็จ"}


@router.get("/api/stages")
def list_stages(
    chapter_id: Optional[int] = None,
    db: Session = Depends(get_db),
    _: User = Depends(get_current_admin),
):
    ensure_admin_schema_and_defaults(db)
    query = (
        db.query(Stage)
        .options(joinedload(Stage.chapter), joinedload(Stage.questions))
        .order_by(Stage.chapter_id.asc(), Stage.stage_number.asc(), Stage.id.asc())
    )
    if chapter_id is not None:
        query = query.filter(Stage.chapter_id == chapter_id)

    stages = query.all()
    return [
        {
            "id": s.id,
            "chapter_id": s.chapter_id,
            "chapter_number": s.chapter.chapter_number if s.chapter else None,
            "chapter_title": s.chapter.title if s.chapter else "",
            "stage_number": s.stage_number,
            "title": s.title,
            "instruction": s.instruction or "",
            "reward_score": s.reward_score,
            "is_active": s.is_active,
            "question_count": len(s.questions or []),
        }
        for s in stages
    ]


@router.post("/api/stages")
def create_stage(
    payload: StageCreateUpdatePayload,
    db: Session = Depends(get_db),
    _: User = Depends(get_current_admin),
):
    chapter = db.query(Chapter).filter(Chapter.id == payload.chapter_id).first()
    if not chapter:
        raise HTTPException(status_code=404, detail="ไม่พบบทเรียนที่เลือก")

    current_stages_count = db.query(Stage).filter(Stage.chapter_id == payload.chapter_id).count()
    if current_stages_count >= 10:
        raise HTTPException(status_code=400, detail="แต่ละบทสามารถมีได้สูงสุด 10 ด่าน")

    duplicate = (
        db.query(Stage)
        .filter(Stage.chapter_id == payload.chapter_id, Stage.stage_number == payload.stage_number)
        .first()
    )
    if duplicate:
        raise HTTPException(status_code=400, detail="หมายเลขด่านซ้ำกันในบทนี้")

    stage = Stage(
        chapter_id=payload.chapter_id,
        stage_number=payload.stage_number,
        title=payload.title.strip(),
        instruction=payload.instruction.strip() if payload.instruction else None,
        reward_score=payload.reward_score,
        is_active=payload.is_active,
    )
    db.add(stage)
    db.commit()
    db.refresh(stage)
    return {"message": "เพิ่มด่านสำเร็จ", "id": stage.id}


@router.put("/api/stages/{stage_id}")
def update_stage(
    stage_id: int,
    payload: StageCreateUpdatePayload,
    db: Session = Depends(get_db),
    _: User = Depends(get_current_admin),
):
    stage = db.query(Stage).filter(Stage.id == stage_id).first()
    if not stage:
        raise HTTPException(status_code=404, detail="ไม่พบด่าน")

    duplicate = (
        db.query(Stage)
        .filter(
            Stage.chapter_id == payload.chapter_id,
            Stage.stage_number == payload.stage_number,
            Stage.id != stage_id,
        )
        .first()
    )
    if duplicate:
        raise HTTPException(status_code=400, detail="หมายเลขด่านซ้ำในบทที่เลือก")

    stage.chapter_id = payload.chapter_id
    stage.stage_number = payload.stage_number
    stage.title = payload.title.strip()
    stage.instruction = payload.instruction.strip() if payload.instruction else None
    stage.reward_score = payload.reward_score
    stage.is_active = payload.is_active
    db.commit()
    return {"message": "แก้ไขด่านสำเร็จ"}


@router.delete("/api/stages/{stage_id}")
def delete_stage(stage_id: int, db: Session = Depends(get_db), _: User = Depends(get_current_admin)):
    stage = db.query(Stage).filter(Stage.id == stage_id).first()
    if not stage:
        raise HTTPException(status_code=404, detail="ไม่พบด่าน")
    db.delete(stage)
    db.commit()
    return {"message": "ลบด่านสำเร็จ"}


# --- 4. จัดการข้อคำถาม 4 ประเภทสไตล์ Duolingo ---
def validate_question_payload(payload: QuestionAdminPayload) -> tuple[str, list[str], str]:
    q_type = (payload.question_type or "multiple_choice").strip()
    if q_type not in VALID_QUESTION_TYPES:
        raise HTTPException(status_code=400, detail="ประเภทคำถามไม่ถูกต้อง")

    cleaned_choices = [c.strip() for c in payload.choices if c and c.strip()]
    correct = payload.correct_answer.strip()

    if not payload.prompt or not payload.prompt.strip():
        raise HTTPException(status_code=400, detail="กรุณาระบุโจทย์คำถาม")

    if q_type in ("multiple_choice", "fill_blank"):
        if len(cleaned_choices) < 2:
            raise HTTPException(status_code=400, detail="ต้องมีตัวเลือกอย่างน้อย 2 ตัวเลือก")
        if not correct or correct not in cleaned_choices:
            raise HTTPException(status_code=400, detail="คำตอบที่ถูกต้องต้องตรงกับตัวเลือกใดตัวเลือกหนึ่ง")
    elif q_type == "word_order":
        if len(cleaned_choices) < 2:
            raise HTTPException(status_code=400, detail="โจทย์เรียงคำ/พยางค์ ต้องมีชิ้นคำอย่างน้อย 2 ชิ้น")
        if not correct:
            correct = " | ".join(cleaned_choices)
    elif q_type == "typing":
        if not correct:
            raise HTTPException(status_code=400, detail="กรุณาระบุคำตอบที่ถูกต้องสำหรับการสะกดคำ/พิมพ์ตอบ")
        if correct not in cleaned_choices:
            cleaned_choices.insert(0, correct)

    return q_type, cleaned_choices, correct


@router.get("/api/questions")
def list_questions(
    chapter_id: Optional[int] = None,
    stage_id: Optional[int] = None,
    question_type: Optional[str] = None,
    q_search: Optional[str] = None,
    db: Session = Depends(get_db),
    _: User = Depends(get_current_admin),
):
    q_type_map = get_question_type_map(db)

    query = (
        db.query(Question)
        .join(Stage, Question.stage_id == Stage.id)
        .join(Chapter, Stage.chapter_id == Chapter.id)
        .options(joinedload(Question.stage).joinedload(Stage.chapter))
        .order_by(
            Chapter.chapter_number.asc(),
            Stage.stage_number.asc(),
            Question.order_index.asc(),
            Question.id.asc(),
        )
    )
    if chapter_id is not None:
        query = query.filter(Stage.chapter_id == chapter_id)
    if stage_id is not None:
        query = query.filter(Question.stage_id == stage_id)
    if q_search and q_search.strip():
        kw = f"%{q_search.strip()}%"
        query = query.filter(Question.prompt.ilike(kw))

    questions = query.all()
    results = []
    for q in questions:
        qt = q_type_map.get(q.id, "multiple_choice")
        if question_type and qt != question_type:
            continue
        results.append(
            {
                "id": q.id,
                "stage_id": q.stage_id,
                "stage_number": q.stage.stage_number if q.stage else None,
                "stage_title": q.stage.title if q.stage else f"ด่าน {q.stage_id}",
                "chapter_id": q.stage.chapter_id if q.stage else None,
                "chapter_number": q.stage.chapter.chapter_number if (q.stage and q.stage.chapter) else None,
                "chapter_title": q.stage.chapter.title if (q.stage and q.stage.chapter) else "",
                "order_index": q.order_index,
                "question_type": qt,
                "prompt": q.prompt,
                "choices": q.choices or [],
                "correct_answer": q.correct_answer,
                "explanation": q.explanation or "",
                "points": q.points,
            }
        )
    return results


@router.post("/api/questions")
def create_question(
    payload: QuestionAdminPayload,
    db: Session = Depends(get_db),
    _: User = Depends(get_current_admin),
):
    ensure_admin_schema_and_defaults(db)
    stage = db.query(Stage).filter(Stage.id == payload.stage_id).first()
    if not stage:
        raise HTTPException(status_code=404, detail="ไม่พบด่านที่เลือก")

    q_type, cleaned_choices, correct = validate_question_payload(payload)

    new_q = Question(
        stage_id=payload.stage_id,
        order_index=payload.order_index,
        prompt=payload.prompt.strip(),
        choices=cleaned_choices,
        correct_answer=correct,
        explanation=payload.explanation.strip() if payload.explanation else None,
        points=payload.points,
    )
    db.add(new_q)
    db.commit()
    db.refresh(new_q)

    db.execute(
        text("UPDATE questions SET question_type = :qt WHERE id = :qid"),
        {"qt": q_type, "qid": new_q.id},
    )
    db.commit()
    return {"message": "เพิ่มคำถามสำเร็จ", "id": new_q.id}


@router.put("/api/questions/{question_id}")
def update_question(
    question_id: int,
    payload: QuestionAdminPayload,
    db: Session = Depends(get_db),
    _: User = Depends(get_current_admin),
):
    ensure_admin_schema_and_defaults(db)
    q = db.query(Question).filter(Question.id == question_id).first()
    if not q:
        raise HTTPException(status_code=404, detail="ไม่พบข้อคำถาม")

    stage = db.query(Stage).filter(Stage.id == payload.stage_id).first()
    if not stage:
        raise HTTPException(status_code=404, detail="ไม่พบด่านที่เลือก")

    q_type, cleaned_choices, correct = validate_question_payload(payload)

    q.stage_id = payload.stage_id
    q.order_index = payload.order_index
    q.prompt = payload.prompt.strip()
    q.choices = cleaned_choices
    q.correct_answer = correct
    q.explanation = payload.explanation.strip() if payload.explanation else None
    q.points = payload.points
    db.commit()

    db.execute(
        text("UPDATE questions SET question_type = :qt WHERE id = :qid"),
        {"qt": q_type, "qid": question_id},
    )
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


# --- 5. จัดการบัญชีผู้ใช้งาน (Users CRUD) ---
@router.get("/api/users")
def list_users(db: Session = Depends(get_db), _: User = Depends(get_current_admin)):
    ensure_admin_schema_and_defaults(db)
    users = (
        db.query(User)
        .options(joinedload(User.role), joinedload(User.profile))
        .order_by(User.id.asc())
        .all()
    )
    return [
        {
            "id": u.id,
            "username": u.username,
            "email": u.email or "-",
            "role_id": u.role_id,
            "role_name": u.role.name if u.role else ("admin" if u.role_id == 2 else "user"),
            "is_active": u.is_active,
            "display_name": getattr(u.profile, "display_name", None) if u.profile else None,
            "energy": getattr(u.profile, "energy", None) if u.profile else None,
            "streak_days": getattr(u.profile, "streak_days", None) if u.profile else None,
        }
        for u in users
    ]


@router.post("/api/users")
def create_user(
    payload: UserCreatePayload,
    db: Session = Depends(get_db),
    _: User = Depends(get_current_admin),
):
    ensure_admin_schema_and_defaults(db)
    username = payload.username.strip()
    if not username or len(username) < 3:
        raise HTTPException(status_code=400, detail="ชื่อผู้ใช้ต้องมีอย่างน้อย 3 ตัวอักษร")
    if len(payload.password) < 4:
        raise HTTPException(status_code=400, detail="รหัสผ่านต้องมีอย่างน้อย 4 ตัวอักษร")

    if db.query(User).filter(User.username == username).first():
        raise HTTPException(status_code=400, detail="ชื่อผู้ใช้นี้มีอยู่แล้วในระบบ")

    email_clean = payload.email.strip() if payload.email and payload.email.strip() else None
    if email_clean and db.query(User).filter(User.email == email_clean).first():
        raise HTTPException(status_code=400, detail="อีเมลนี้มีอยู่แล้วในระบบ")

    role = db.query(Role).filter(Role.id == payload.role_id).first()
    if not role:
        raise HTTPException(status_code=400, detail="ไม่พบสิทธิ์ (role_id) ที่เลือก")

    new_user = User(
        username=username,
        email=email_clean,
        password_hash=hash_password(payload.password),
        role_id=payload.role_id,
        is_active=payload.is_active,
    )
    db.add(new_user)
    db.commit()
    db.refresh(new_user)
    return {"message": f"สร้างบัญชี '{new_user.username}' สำเร็จ", "id": new_user.id}


@router.patch("/api/users/{user_id}")
def update_user(
    user_id: int,
    payload: UserUpdateRequest,
    db: Session = Depends(get_db),
    current_admin: User = Depends(get_current_admin),
):
    target_user = db.query(User).filter(User.id == user_id).first()
    if not target_user:
        raise HTTPException(status_code=404, detail="ไม่พบบัญชีผู้ใช้งาน")

    if payload.role_id is not None:
        role = db.query(Role).filter(Role.id == payload.role_id).first()
        if not role:
            raise HTTPException(status_code=400, detail="ไม่พบสิทธิ์ (role_id) ที่ระบุ")
        if target_user.id == current_admin.id and payload.role_id != 2:
            raise HTTPException(status_code=400, detail="ไม่สามารถลดสิทธิ์บัญชี Admin ที่กำลังใช้งานอยู่ได้")
        target_user.role_id = payload.role_id

    if payload.is_active is not None:
        if target_user.id == current_admin.id and not payload.is_active:
            raise HTTPException(status_code=400, detail="ไม่สามารถระงับบัญชีที่กำลังล็อกอินอยู่ได้")
        target_user.is_active = payload.is_active

    if payload.email is not None:
        email_clean = payload.email.strip() or None
        if email_clean:
            dup_email = (
                db.query(User)
                .filter(User.email == email_clean, User.id != user_id)
                .first()
            )
            if dup_email:
                raise HTTPException(status_code=400, detail="อีเมลนี้ถูกใช้งานแล้ว")
        target_user.email = email_clean

    if payload.new_password:
        if len(payload.new_password) < 4:
            raise HTTPException(status_code=400, detail="รหัสผ่านใหม่ต้องมีอย่างน้อย 4 ตัวอักษร")
        target_user.password_hash = hash_password(payload.new_password)

    db.commit()
    return {"message": "อัปเดตบัญชีผู้ใช้งานสำเร็จ"}


@router.delete("/api/users/{user_id}")
def delete_user(
    user_id: int,
    db: Session = Depends(get_db),
    current_admin: User = Depends(get_current_admin),
):
    target_user = db.query(User).filter(User.id == user_id).first()
    if not target_user:
        raise HTTPException(status_code=404, detail="ไม่พบบัญชีผู้ใช้งาน")
    if target_user.id == current_admin.id:
        raise HTTPException(status_code=400, detail="ไม่สามารถลบบัญชีที่กำลังใช้งานอยู่ได้")

    db.delete(target_user)
    db.commit()
    return {"message": "ลบบัญชีผู้ใช้งานสำเร็จ"}


ADMIN_HTML_TEMPLATE = """<!DOCTYPE html>
<html lang="th">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0">
<title>อักขราผจญภัย ไขคำพิชิตหมอก - Admin Panel</title>
<style>
  :root {
    --bg: #0b1120; --card: #162032; --card-sub: #0f172a; --text: #f8fafc;
    --muted: #94a3b8; --primary: #3b82f6; --accent: #10b981;
    --danger: #ef4444; --warn: #f59e0b; --border: #283548;
  }
  * { box-sizing: border-box; font-family: system-ui, -apple-system, sans-serif; }
  body { margin: 0; background: var(--bg); color: var(--text); }
  .hidden { display: none !important; }
  .login-wrap { min-height: 100vh; display: flex; align-items: center; justify-content: center; padding: 1rem; }
  .login-box { background: var(--card); padding: 2rem; border-radius: 14px; width: 100%; max-width: 390px; border: 1px solid var(--border); }
  .login-box h2 { margin-top: 0; text-align: center; }
  input, select, textarea {
    width: 100%; padding: 0.62rem 0.75rem; margin-top: 0.3rem; margin-bottom: 0.9rem;
    border-radius: 8px; border: 1px solid var(--border); background: var(--card-sub); color: var(--text);
  }
  input:focus, select:focus, textarea:focus { outline: none; border-color: var(--primary); }
  button {
    padding: 0.58rem 1rem; border: none; border-radius: 8px; cursor: pointer;
    font-weight: 600; color: white; background: var(--primary); transition: opacity 0.15s;
  }
  button:hover { opacity: 0.9; }
  .btn-danger { background: var(--danger); }
  .btn-success { background: var(--accent); color: #052e16; }
  .btn-warn { background: var(--warn); color: #1c1917; }
  .btn-muted { background: #475569; }
  .btn-sm { padding: 0.35rem 0.65rem; font-size: 0.82rem; margin-right: 0.25rem; margin-bottom: 0.2rem; }
  header {
    background: var(--card); padding: 1rem 2rem; border-bottom: 1px solid var(--border);
    display: flex; justify-content: space-between; align-items: center; flex-wrap: wrap; gap: 0.5rem;
  }
  .container { max-width: 1260px; margin: 1.5rem auto; padding: 0 1rem; }
  .tabs { display: flex; gap: 0.5rem; margin-bottom: 1.25rem; flex-wrap: wrap; }
  .tab-btn { background: var(--card); border: 1px solid var(--border); color: var(--muted); }
  .tab-btn.active { background: var(--primary); color: white; border-color: var(--primary); }
  .card {
    background: var(--card); padding: 1.35rem; border-radius: 14px;
    border: 1px solid var(--border); margin-bottom: 1.5rem; overflow-x: auto;
  }
  .type-selector {
    display: grid; grid-template-columns: repeat(auto-fit, minmax(220px, 1fr));
    gap: 0.65rem; margin-bottom: 1.1rem;
  }
  .type-card {
    background: var(--card-sub); border: 2px solid var(--border); border-radius: 10px;
    padding: 0.75rem 0.9rem; cursor: pointer; transition: all 0.15s;
  }
  .type-card.active { border-color: var(--accent); background: rgba(16, 185, 129, 0.12); }
  .type-card-title { font-weight: 700; font-size: 0.95rem; margin-bottom: 0.25rem; }
  .type-card-desc { color: var(--muted); font-size: 0.8rem; line-height: 1.35; }
  .preview-box {
    background: var(--card-sub); border: 1px dashed #3b82f6; border-radius: 10px;
    padding: 0.9rem 1rem; margin-bottom: 1rem;
  }
  .word-chips { display: flex; flex-wrap: wrap; gap: 0.45rem; margin-top: 0.45rem; }
  .chip {
    background: #1e293b; border: 1px solid #475569; padding: 0.3rem 0.65rem;
    border-radius: 8px; font-size: 0.88rem; display: inline-flex; align-items: center; gap: 0.4rem;
  }
  .chip button {
    background: transparent; color: #f87171; padding: 0; font-size: 0.95rem; line-height: 1;
  }
  table { width: 100%; border-collapse: collapse; font-size: 0.88rem; }
  th, td { text-align: left; padding: 0.65rem; border-bottom: 1px solid var(--border); vertical-align: top; }
  th { color: var(--muted); }
  .grid-2 { display: grid; grid-template-columns: repeat(auto-fit, minmax(260px, 1fr)); gap: 0.85rem; }
  .grid-3 { display: grid; grid-template-columns: repeat(auto-fit, minmax(200px, 1fr)); gap: 0.85rem; }
  .grid-4 { display: grid; grid-template-columns: repeat(auto-fit, minmax(180px, 1fr)); gap: 0.75rem; }
  .badge { padding: 0.22rem 0.55rem; border-radius: 99px; font-size: 0.75rem; font-weight: 600; display: inline-block; }
  .badge-mc { background: #1d4ed8; }
  .badge-fb { background: #047857; }
  .badge-wo { background: #7c3aed; }
  .badge-tp { background: #b45309; }
  .badge-admin { background: #7c3aed; }
  .badge-user { background: #334155; }
  .badge-active { background: #15803d; }
  .badge-ban { background: #b91c1c; }
  .error-msg { color: #f87171; font-size: 0.9rem; margin-bottom: 0.75rem; text-align: center; }
  .toast {
    position: fixed; bottom: 1rem; right: 1rem; background: #16a34a; color: white;
    padding: 0.75rem 1.15rem; border-radius: 8px; font-weight: 600; z-index: 999;
    box-shadow: 0 10px 25px rgba(0,0,0,0.45);
  }
  .toast.err { background: #dc2626; }
</style>
</head>
<body>

<div id="login-view" class="login-wrap">
  <div class="login-box">
    <h2>Admin Login</h2>
    <p style="text-align:center;color:var(--muted);font-size:0.88rem;">อักขราผจญภัย ไขคำพิชิตหมอก</p>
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
    <div>
      <strong>อักขราผจญภัย ไขคำพิชิตหมอก</strong>
      <span style="color:var(--muted);font-size:0.88rem;"> | ระบบจัดการคำถามสไตล์ Duolingo, บท/ด่าน และบัญชีผู้ใช้</span>
    </div>
    <div>
      <span id="admin-name" style="margin-right:1rem;color:var(--muted);"></span>
      <button class="btn-danger btn-sm" onclick="logout()">ออกจากระบบ</button>
    </div>
  </header>

  <div class="container">
    <div class="tabs">
      <button id="tab-questions" class="tab-btn active" onclick="switchTab('questions')">จัดการข้อคำถาม (4 รูปแบบ)</button>
      <button id="tab-curriculum" class="tab-btn" onclick="switchTab('curriculum')">จัดการบทและด่าน (5 บท / 5–10 ด่าน)</button>
      <button id="tab-users" class="tab-btn" onclick="switchTab('users')">จัดการบัญชีผู้ใช้ (Users)</button>
    </div>

    <!-- แท็บ 1: จัดการข้อคำถาม -->
    <div id="panel-questions">
      <div class="card">
        <h3 id="q-form-title" style="margin-top:0;">เพิ่มข้อคำถามใหม่</h3>
        <input type="hidden" id="q-id">
        <input type="hidden" id="q-type" value="multiple_choice">

        <label style="font-weight:700;">1. เลือกรูปแบบคำถาม (ตัด ฟัง / พูด / แปลความหมาย ออกแล้ว)</label>
        <div class="type-selector" style="margin-top:0.4rem;">
          <div id="type-card-multiple_choice" class="type-card active" onclick="selectQuestionType('multiple_choice')">
            <div class="type-card-title">1) เลือกตัวเลือก (Multiple Choice)</div>
            <div class="type-card-desc">ถาม-ตอบปรนัย เลือก 1 ข้อที่ถูกต้อง เช่น มาตราตัวสะกด ชนิดคำ</div>
          </div>
          <div id="type-card-fill_blank" class="type-card" onclick="selectQuestionType('fill_blank')">
            <div class="type-card-title">2) เติมคำในช่องว่าง (Fill in the Blank)</div>
            <div class="type-card-desc">ใส่ ___ ในประโยค แล้วเลือกคำจากตัวเลือกมาเติมให้สมบูรณ์</div>
          </div>
          <div id="type-card-word_order" class="type-card" onclick="selectQuestionType('word_order')">
            <div class="type-card-title">3) เรียงคำ / เรียงพยางค์ (Word Order)</div>
            <div class="type-card-desc">แยกชิ้นคำหรือพยางค์เป็นการ์ด ให้ผู้เล่นกดเรียงลำดับให้ถูกต้อง</div>
          </div>
          <div id="type-card-typing" class="type-card" onclick="selectQuestionType('typing')">
            <div class="type-card-title">4) สะกดคำ / พิมพ์ตอบ (Typing)</div>
            <div class="type-card-desc">ผู้เล่นพิมพ์คำสะกดหรือคำผันวรรณยุกต์ตรง ๆ พร้อมรองรับคำตอบสำรอง</div>
          </div>
        </div>

        <div class="grid-4">
          <div>
            <label>บทเรียน (1–5)</label>
            <select id="q-chapter" onchange="onFormChapterChange()"></select>
          </div>
          <div>
            <label>ด่านย่อย (Stage)</label>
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

        <!-- โซนฟอร์มสำหรับ Multiple Choice และ Fill in the Blank -->
        <div id="fields-choice-based">
          <div style="display:flex;justify-content:space-between;align-items:center;flex-wrap:wrap;gap:0.4rem;">
            <label id="prompt-label-choice">โจทย์คำถาม</label>
            <button id="btn-insert-blank" type="button" class="btn-sm btn-muted hidden" onclick="insertBlankToken()">+ แทรกช่องว่าง ___</button>
          </div>
          <input type="text" id="q-prompt-choice" oninput="renderLivePreview()" placeholder="เช่น คำใดสะกดด้วยมาตรา แม่ กก">

          <div class="grid-4">
            <div>
              <label>ตัวเลือกที่ 1</label>
              <input type="text" id="choice-1" oninput="syncCorrectDropdown(); renderLivePreview();" placeholder="ตัวเลือก 1">
            </div>
            <div>
              <label>ตัวเลือกที่ 2</label>
              <input type="text" id="choice-2" oninput="syncCorrectDropdown(); renderLivePreview();" placeholder="ตัวเลือก 2">
            </div>
            <div>
              <label>ตัวเลือกที่ 3</label>
              <input type="text" id="choice-3" oninput="syncCorrectDropdown(); renderLivePreview();" placeholder="ตัวเลือก 3">
            </div>
            <div>
              <label>ตัวเลือกที่ 4</label>
              <input type="text" id="choice-4" oninput="syncCorrectDropdown(); renderLivePreview();" placeholder="ตัวเลือก 4">
            </div>
          </div>

          <div class="grid-2">
            <div>
              <label>คำตอบที่ถูกต้อง *</label>
              <select id="q-correct-select" onchange="renderLivePreview()"></select>
            </div>
            <div>
              <label>คำอธิบายเฉลย (ไม่บังคับ)</label>
              <input type="text" id="q-explanation-choice" placeholder="เช่น สุนัข มี ข อยู่ในมาตราแม่ กก">
            </div>
          </div>
        </div>

        <!-- โซนฟอร์มสำหรับ Word Order (เรียงคำ / พยางค์) -->
        <div id="fields-word-order" class="hidden">
          <label>คำสั่ง / โจทย์เรียงคำหรือพยางค์</label>
          <input type="text" id="q-prompt-wo" oninput="renderLivePreview()" placeholder="เช่น เรียงคำต่อไปนี้ให้เป็นประโยคที่สมบูรณ์">

          <label>พิมพ์ประโยคหรือคำที่เรียงถูกต้อง (ระบบจะแยกชิ้นคำให้อัตโนมัติเมื่อเว้นวรรค หรือคั่นด้วย |)</label>
          <div style="display:flex;gap:0.5rem;align-items:flex-start;">
            <input type="text" id="wo-sentence-input" placeholder="เช่น น้อง | อ่าน | หนังสือ | ใน | ห้องสมุด หรือ น้อง อ่าน หนังสือ">
            <button type="button" class="btn-warn" style="margin-top:0.3rem;white-space:nowrap;" onclick="splitWordTiles()">แยกชิ้นคำ</button>
          </div>

          <label>ชิ้นคำ / การ์ดที่จะสุ่มให้ผู้เล่นกดเรียง (ปรับลำดับหรือเพิ่ม/ลบทีละชิ้นได้)</label>
          <div style="display:flex;gap:0.5rem;">
            <input type="text" id="wo-add-tile" placeholder="เพิ่มชิ้นคำทีละชิ้น เช่น พญานาคน้อย" onkeydown="if(event.key==='Enter'){event.preventDefault();addSingleTile();}">
            <button type="button" style="margin-top:0.3rem;white-space:nowrap;" onclick="addSingleTile()">+ เพิ่มชิ้น</button>
          </div>
          <div id="wo-tiles-container" class="word-chips" style="margin-bottom:0.9rem;"></div>

          <div class="grid-2">
            <div>
              <label>ลำดับเฉลยที่ถูกต้อง (ระบบสร้างจากลำดับชิ้นคำด้านบนให้อัตโนมัติ)</label>
              <input type="text" id="wo-correct-answer" oninput="renderLivePreview()" placeholder="เช่น น้อง | อ่าน | หนังสือ">
            </div>
            <div>
              <label>คำอธิบายเฉลย (ไม่บังคับ)</label>
              <input type="text" id="q-explanation-wo" placeholder="อธิบายโครงสร้างประโยค ประธาน + กริยา + กรรม">
            </div>
          </div>
        </div>

        <!-- โซนฟอร์มสำหรับ Typing (สะกดคำ / พิมพ์ตอบ) -->
        <div id="fields-typing" class="hidden">
          <label>โจทย์สะกดคำ / ผันวรรณยุกต์ / พิมพ์ตอบ</label>
          <input type="text" id="q-prompt-typing" oninput="renderLivePreview()" placeholder="เช่น จงพิมพ์คำอ่านหรือคำสะกดที่ถูกต้องของคำว่า 'อัศจรรย์'">

          <div class="grid-3">
            <div>
              <label>คำตอบหลักที่ถูกต้อง *</label>
              <input type="text" id="typing-main-answer" oninput="renderLivePreview()" placeholder="เช่น อัศจรรย์">
            </div>
            <div>
              <label>คำตอบสำรองที่ยอมรับได้ (คั่นด้วย , ถ้ามี)</label>
              <input type="text" id="typing-alt-answers" oninput="renderLivePreview()" placeholder="เช่น อัด-สะ-จัน, อัศจรรย์">
            </div>
            <div>
              <label>คำอธิบายเฉลย (ไม่บังคับ)</label>
              <input type="text" id="q-explanation-typing" placeholder="อธิบายหลักการสะกดหรือการผันอักษร">
            </div>
          </div>
        </div>

        <!-- ตัวอย่างหน้าตาโจทย์ในเกม -->
        <div class="preview-box">
          <div style="font-size:0.8rem;color:#60a5fa;font-weight:700;margin-bottom:0.35rem;">ตัวอย่างการแสดงผลในเกม (Live Preview)</div>
          <div id="live-preview-content" style="font-size:0.93rem;"></div>
        </div>

        <button class="btn-success" onclick="saveQuestion()">บันทึกคำถามลงฐานข้อมูล</button>
        <button id="q-cancel-btn" class="btn-muted hidden" onclick="resetQForm()">ยกเลิกการแก้ไข</button>
      </div>

      <!-- ตารางแสดงรายการคำถาม -->
      <div class="card">
        <h3 style="margin-top:0;">รายการข้อคำถามทั้งหมด</h3>
        <div class="grid-4" style="margin-bottom:0.75rem;">
          <div>
            <label>กรองตามบท</label>
            <select id="filter-chapter" onchange="onFilterChapterChange()"></select>
          </div>
          <div>
            <label>กรองตามด่าน</label>
            <select id="filter-stage" onchange="loadQuestions()"></select>
          </div>
          <div>
            <label>กรองตามรูปแบบโจทย์</label>
            <select id="filter-type" onchange="loadQuestions()">
              <option value="">-- ทุกรูปแบบ (4 แบบ) --</option>
              <option value="multiple_choice">เลือกตัวเลือก (Multiple Choice)</option>
              <option value="fill_blank">เติมคำในช่องว่าง (Fill Blank)</option>
              <option value="word_order">เรียงคำ/พยางค์ (Word Order)</option>
              <option value="typing">สะกดคำ/พิมพ์ตอบ (Typing)</option>
            </select>
          </div>
          <div>
            <label>ค้นหาโจทย์คำถาม</label>
            <input type="text" id="filter-search" oninput="loadQuestions()" placeholder="พิมพ์คำค้นหา...">
          </div>
        </div>

        <table>
          <thead>
            <tr>
              <th>ID</th>
              <th>บท / ด่าน</th>
              <th>รูปแบบ</th>
              <th>โจทย์คำถาม</th>
              <th>ตัวเลือก / ชิ้นคำ</th>
              <th>เฉลย</th>
              <th>คะแนน</th>
              <th>จัดการ</th>
            </tr>
          </thead>
          <tbody id="questions-tbody"></tbody>
        </table>
      </div>
    </div>

    <!-- แท็บ 2: จัดการบทและด่าน -->
    <div id="panel-curriculum" class="hidden">
      <div class="card">
        <h3 style="margin-top:0;">โครงสร้าง 5 บทเรียน (และฉากแอนิเมชัน 3 มิติก่อนเริ่มบท)</h3>
        <table>
          <thead>
            <tr>
              <th>บทที่</th>
              <th>ชื่อบท</th>
              <th>3D Scene Key / ระยะเวลา</th>
              <th>จำนวนด่าน</th>
              <th>สถานะ</th>
              <th>แก้ไขบท</th>
            </tr>
          </thead>
          <tbody id="chapters-tbody"></tbody>
        </table>

        <div id="chapter-edit-box" class="hidden" style="margin-top:1.25rem;padding-top:1rem;border-top:1px solid var(--border);">
          <h4 id="chap-edit-title" style="margin-top:0;">แก้ไขบทเรียน</h4>
          <input type="hidden" id="chap-id">
          <div class="grid-2">
            <div>
              <label>ชื่อบท</label>
              <input type="text" id="chap-title">
            </div>
            <div>
              <label>3D Scene Key</label>
              <input type="text" id="chap-scene-key">
            </div>
          </div>
          <div class="grid-3">
            <div>
              <label>ความยาวแอนิเมชัน (วินาที)</label>
              <input type="number" id="chap-duration" min="1">
            </div>
            <div>
              <label>สถานะบท</label>
              <select id="chap-active">
                <option value="true">เปิดใช้งาน</option>
                <option value="false">ปิดใช้งาน</option>
              </select>
            </div>
            <div>
              <label>คำอธิบายบท</label>
              <input type="text" id="chap-desc">
            </div>
          </div>
          <button class="btn-success" onclick="saveChapter()">บันทึกการแก้ไขบท</button>
          <button class="btn-muted" onclick="closeChapterEdit()">ปิดฟอร์ม</button>
        </div>
      </div>

      <div class="card">
        <h3 id="stage-form-title" style="margin-top:0;">เพิ่ม / แก้ไขด่านย่อย (กำหนด 5–10 ด่านต่อบท)</h3>
        <input type="hidden" id="stage-id">
        <div class="grid-4">
          <div>
            <label>เลือกบท</label>
            <select id="st-chapter"></select>
          </div>
          <div>
            <label>ลำดับด่านที่ (1–10)</label>
            <input type="number" id="st-number" min="1" max="10" value="1">
          </div>
          <div>
            <label>ชื่อด่าน</label>
            <input type="text" id="st-title" placeholder="เช่น ด่านที่ 1 แยกพยางค์">
          </div>
          <div>
            <label>คะแนนรางวัลผ่านด่าน</label>
            <input type="number" id="st-reward" min="10" value="100">
          </div>
        </div>
        <div class="grid-2">
          <div>
            <label>คำแนะนำประจำด่าน</label>
            <input type="text" id="st-instruction" placeholder="คำแนะนำก่อนเริ่มทำแบบทดสอบในด่าน">
          </div>
          <div>
            <label>สถานะด่าน</label>
            <select id="st-active">
              <option value="true">เปิดใช้งาน</option>
              <option value="false">ปิดใช้งาน</option>
            </select>
          </div>
        </div>
        <button class="btn-success" onclick="saveStage()">บันทึกด่าน</button>
        <button id="st-cancel-btn" class="btn-muted hidden" onclick="resetStageForm()">ยกเลิกการแก้ไข</button>

        <table style="margin-top:1.25rem;">
          <thead>
            <tr>
              <th>ID</th>
              <th>บท</th>
              <th>ด่านที่</th>
              <th>ชื่อด่าน</th>
              <th>จำนวนคำถาม</th>
              <th>คะแนน</th>
              <th>สถานะ</th>
              <th>จัดการ</th>
            </tr>
          </thead>
          <tbody id="stages-tbody"></tbody>
        </table>
      </div>
    </div>

    <!-- แท็บ 3: จัดการบัญชีผู้ใช้งาน -->
    <div id="panel-users" class="hidden">
      <div class="card">
        <h3 style="margin-top:0;">สร้างบัญชีผู้ใช้งานใหม่</h3>
        <div class="grid-4">
          <div>
            <label>Username *</label>
            <input type="text" id="new-u-username" placeholder="เช่น player01 หรือ teacher01">
          </div>
          <div>
            <label>Email (ไม่บังคับ)</label>
            <input type="email" id="new-u-email" placeholder="name@example.com">
          </div>
          <div>
            <label>รหัสผ่าน *</label>
            <input type="password" id="new-u-password" placeholder="อย่างน้อย 4 ตัวอักษร">
          </div>
          <div>
            <label>สิทธิ์ (Role)</label>
            <select id="new-u-role">
              <option value="1">1 - ผู้เล่นทั่วไป (user)</option>
              <option value="2">2 - ผู้ดูแลระบบ (admin)</option>
            </select>
          </div>
        </div>
        <button class="btn-success" onclick="createUser()">+ สร้างบัญชีผู้ใช้</button>
      </div>

      <div class="card">
        <h3 style="margin-top:0;">รายชื่อบัญชีผู้ใช้งานทั้งหมด</h3>
        <table>
          <thead>
            <tr>
              <th>ID</th>
              <th>Username</th>
              <th>Email</th>
              <th>สิทธิ์ (Role)</th>
              <th>สถานะ</th>
              <th>ข้อมูลผู้เล่น (พลังงาน / ไฟต่อเนื่อง)</th>
              <th>จัดการ</th>
            </tr>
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
let chaptersCache = [];
let stagesCache = [];
let questionsCache = [];
let wordTiles = [];

const TYPE_META = {
  multiple_choice: { label: "เลือกตัวเลือก", badge: "badge-mc" },
  fill_blank: { label: "เติมคำในช่องว่าง", badge: "badge-fb" },
  word_order: { label: "เรียงคำ/พยางค์", badge: "badge-wo" },
  typing: { label: "สะกดคำ/พิมพ์ตอบ", badge: "badge-tp" },
};

function authHeaders() {
  return { "Content-Type": "application/json", "Authorization": "Bearer " + token };
}

function showToast(msg, isErr = false) {
  const el = document.createElement("div");
  el.className = "toast" + (isErr ? " err" : "");
  el.textContent = msg;
  document.body.appendChild(el);
  setTimeout(() => el.remove(), 2800);
}

function escapeHtml(str) {
  return String(str || "")
    .replace(/&/g, "&amp;")
    .replace(/</g, "&lt;")
    .replace(/>/g, "&gt;")
    .replace(/"/g, "&quot;");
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
  selectQuestionType("multiple_choice");
  await loadChaptersAndStages();
  await loadQuestions();
  await loadUsers();
}

function switchTab(tab) {
  document.getElementById("panel-questions").classList.toggle("hidden", tab !== "questions");
  document.getElementById("panel-curriculum").classList.toggle("hidden", tab !== "curriculum");
  document.getElementById("panel-users").classList.toggle("hidden", tab !== "users");

  document.getElementById("tab-questions").classList.toggle("active", tab === "questions");
  document.getElementById("tab-curriculum").classList.toggle("active", tab === "curriculum");
  document.getElementById("tab-users").classList.toggle("active", tab === "users");
}

function selectQuestionType(type) {
  document.getElementById("q-type").value = type;
  Object.keys(TYPE_META).forEach(k => {
    const card = document.getElementById("type-card-" + k);
    if (card) card.classList.toggle("active", k === type);
  });

  const isChoiceBased = type === "multiple_choice" || type === "fill_blank";
  document.getElementById("fields-choice-based").classList.toggle("hidden", !isChoiceBased);
  document.getElementById("fields-word-order").classList.toggle("hidden", type !== "word_order");
  document.getElementById("fields-typing").classList.toggle("hidden", type !== "typing");

  if (type === "fill_blank") {
    document.getElementById("prompt-label-choice").textContent = "ประโยคเติมคำในช่องว่าง (ใช้ ___ แทนช่องว่าง)";
    document.getElementById("q-prompt-choice").placeholder = "เช่น พญานาคน้อยมอบ ___ วิเศษให้แก่นักเรียน";
    document.getElementById("btn-insert-blank").classList.remove("hidden");
  } else if (type === "multiple_choice") {
    document.getElementById("prompt-label-choice").textContent = "โจทย์คำถามปรนัย";
    document.getElementById("q-prompt-choice").placeholder = "เช่น คำใดสะกดด้วยมาตรา แม่ กก";
    document.getElementById("btn-insert-blank").classList.add("hidden");
  }
  renderLivePreview();
}

function insertBlankToken() {
  const input = document.getElementById("q-prompt-choice");
  const pos = input.selectionStart || input.value.length;
  const val = input.value;
  input.value = val.slice(0, pos) + " ___ " + val.slice(pos);
  input.focus();
  renderLivePreview();
}

function getChoiceInputs() {
  return [1, 2, 3, 4].map(i => document.getElementById(`choice-${i}`).value.trim()).filter(Boolean);
}

function syncCorrectDropdown(preferred = "") {
  const choices = getChoiceInputs();
  const sel = document.getElementById("q-correct-select");
  const current = preferred || sel.value;
  sel.innerHTML = `<option value="">-- เลือกคำตอบที่ถูกต้อง --</option>` +
    choices.map(c => `<option value="${escapeHtml(c)}">${escapeHtml(c)}</option>`).join("");
  if (current && choices.includes(current)) {
    sel.value = current;
  }
}

function splitWordTiles() {
  const raw = document.getElementById("wo-sentence-input").value.trim();
  if (!raw) return;
  const parts = raw.includes("|") ? raw.split("|") : raw.split(/\\s+/);
  wordTiles = parts.map(s => s.trim()).filter(Boolean);
  renderWordTiles();
}

function addSingleTile() {
  const inp = document.getElementById("wo-add-tile");
  const val = inp.value.trim();
  if (!val) return;
  wordTiles.push(val);
  inp.value = "";
  renderWordTiles();
}

function removeWordTile(idx) {
  wordTiles.splice(idx, 1);
  renderWordTiles();
}

function renderWordTiles() {
  const box = document.getElementById("wo-tiles-container");
  box.innerHTML = wordTiles.map((t, idx) => `
    <span class="chip">${idx + 1}. ${escapeHtml(t)} <button type="button" onclick="removeWordTile(${idx})">×</button></span>
  `).join("");
  document.getElementById("wo-correct-answer").value = wordTiles.join(" | ");
  renderLivePreview();
}

function renderLivePreview() {
  const type = document.getElementById("q-type").value;
  const box = document.getElementById("live-preview-content");

  if (type === "multiple_choice" || type === "fill_blank") {
    const prompt = document.getElementById("q-prompt-choice").value.trim() || "(ยังไม่ได้กรอกโจทย์)";
    const choices = getChoiceInputs();
    const correct = document.getElementById("q-correct-select").value;
    box.innerHTML = `
      <div style="margin-bottom:0.45rem;"><strong>โจทย์:</strong> ${escapeHtml(prompt)}</div>
      <div class="word-chips">
        ${choices.map(c => `<span class="chip" style="${c === correct ? 'border-color:#10b981;color:#34d399;font-weight:700;' : ''}">${escapeHtml(c)}${c === correct ? ' ✓' : ''}</span>`).join("") || '<span style="color:var(--muted)">ยังไม่มีตัวเลือก</span>'}
      </div>
    `;
  } else if (type === "word_order") {
    const prompt = document.getElementById("q-prompt-wo").value.trim() || "เรียงคำ/พยางค์ต่อไปนี้ให้ถูกต้อง";
    const ans = document.getElementById("wo-correct-answer").value.trim();
    box.innerHTML = `
      <div style="margin-bottom:0.45rem;"><strong>คำสั่ง:</strong> ${escapeHtml(prompt)}</div>
      <div class="word-chips">
        ${wordTiles.map(t => `<span class="chip">${escapeHtml(t)}</span>`).join("") || '<span style="color:var(--muted)">ยังไม่มีชิ้นคำ</span>'}
      </div>
      <div style="margin-top:0.45rem;color:#34d399;font-size:0.85rem;"><strong>ลำดับที่ถูกต้อง:</strong> ${escapeHtml(ans || "-")}</div>
    `;
  } else if (type === "typing") {
    const prompt = document.getElementById("q-prompt-typing").value.trim() || "(ยังไม่ได้กรอกโจทย์)";
    const mainAns = document.getElementById("typing-main-answer").value.trim() || "-";
    const altAns = document.getElementById("typing-alt-answers").value.trim();
    box.innerHTML = `
      <div style="margin-bottom:0.4rem;"><strong>โจทย์:</strong> ${escapeHtml(prompt)}</div>
      <div style="color:#34d399;font-size:0.86rem;"><strong>คำตอบที่ตรวจผ่าน:</strong> ${escapeHtml(mainAns)}${altAns ? ` (สำรอง: ${escapeHtml(altAns)})` : ""}</div>
    `;
  }
}

async function loadChaptersAndStages() {
  const [chapRes, stRes] = await Promise.all([
    fetch(API_BASE + "/chapters", { headers: authHeaders() }),
    fetch(API_BASE + "/stages", { headers: authHeaders() }),
  ]);
  if (chapRes.status === 401 || chapRes.status === 403 || stRes.status === 401 || stRes.status === 403) {
    return logout();
  }
  chaptersCache = await chapRes.json();
  stagesCache = await stRes.json();

  populateChapterSelects();
  populateStageSelects();
  renderChaptersTable();
  renderStagesTable();
}

function populateChapterSelects() {
  const chapOpts = chaptersCache.map(c => `<option value="${c.id}">บทที่ ${c.chapter_number}: ${escapeHtml(c.title)}</option>`).join("");
  document.getElementById("q-chapter").innerHTML = chapOpts;
  document.getElementById("st-chapter").innerHTML = chapOpts;
  document.getElementById("filter-chapter").innerHTML = `<option value="">-- ทุกบท (1–5) --</option>` + chapOpts;
}

function populateStageSelects(selectedStageId = null) {
  const formChapId = parseInt(document.getElementById("q-chapter").value);
  const filteredFormStages = stagesCache.filter(s => s.chapter_id === formChapId);
  const qStageSel = document.getElementById("q-stage");
  if (filteredFormStages.length === 0) {
    qStageSel.innerHTML = `<option value="">-- กรุณาเพิ่มด่านในแท็บจัดการบทและด่านก่อน --</option>`;
  } else {
    qStageSel.innerHTML = filteredFormStages
      .map(s => `<option value="${s.id}">ด่านที่ ${s.stage_number}: ${escapeHtml(s.title)}</option>`)
      .join("");
    if (selectedStageId && filteredFormStages.some(s => s.id === selectedStageId)) {
      qStageSel.value = selectedStageId;
    }
  }

  const filterChapVal = document.getElementById("filter-chapter").value;
  const filterStages = filterChapVal
    ? stagesCache.filter(s => s.chapter_id === parseInt(filterChapVal))
    : stagesCache;
  document.getElementById("filter-stage").innerHTML =
    `<option value="">-- ทุกด่าน --</option>` +
    filterStages.map(s => `<option value="${s.id}">บท ${s.chapter_number} · ด่าน ${s.stage_number}: ${escapeHtml(s.title)}</option>`).join("");
}

function onFormChapterChange() {
  populateStageSelects();
}

function onFilterChapterChange() {
  populateStageSelects();
  loadQuestions();
}

async function loadQuestions() {
  const chapId = document.getElementById("filter-chapter").value;
  const stId = document.getElementById("filter-stage").value;
  const qType = document.getElementById("filter-type").value;
  const kw = document.getElementById("filter-search").value.trim();

  const params = new URLSearchParams();
  if (chapId) params.set("chapter_id", chapId);
  if (stId) params.set("stage_id", stId);
  if (qType) params.set("question_type", qType);
  if (kw) params.set("q_search", kw);

  const res = await fetch(`${API_BASE}/questions?${params.toString()}`, { headers: authHeaders() });
  if (!res.ok) return;
  questionsCache = await res.json();

  const tbody = document.getElementById("questions-tbody");
  tbody.innerHTML = questionsCache.map(q => {
    const meta = TYPE_META[q.question_type] || TYPE_META.multiple_choice;
    return `
      <tr>
        <td>${q.id}</td>
        <td><strong>บท ${q.chapter_number ?? "-"}</strong><br><small style="color:var(--muted)">ด่าน ${q.stage_number ?? "-"} (#${q.order_index})</small></td>
        <td><span class="badge ${meta.badge}">${meta.label}</span></td>
        <td>${escapeHtml(q.prompt)}${q.explanation ? `<br><small style="color:var(--muted)">เฉลย: ${escapeHtml(q.explanation)}</small>` : ""}</td>
        <td>${(q.choices || []).map((c, idx) => `${idx + 1}. ${escapeHtml(c)}`).join("<br>")}</td>
        <td><strong>${escapeHtml(q.correct_answer)}</strong></td>
        <td>${q.points}</td>
        <td>
          <button class="btn-sm" onclick="editQuestionById(${q.id})">แก้ไข</button>
          <button class="btn-danger btn-sm" onclick="deleteQuestion(${q.id})">ลบ</button>
        </td>
      </tr>
    `;
  }).join("") || `<tr><td colspan="8" style="color:var(--muted);text-align:center;">ไม่พบข้อคำถามตามเงื่อนไขที่เลือก</td></tr>`;
}

function editQuestionById(id) {
  const q = questionsCache.find(item => item.id === id);
  if (!q) return;

  const qt = q.question_type || "multiple_choice";
  selectQuestionType(qt);

  document.getElementById("q-form-title").textContent = "แก้ไขข้อคำถาม ID: " + q.id;
  document.getElementById("q-id").value = q.id;
  if (q.chapter_id) {
    document.getElementById("q-chapter").value = q.chapter_id;
    populateStageSelects(q.stage_id);
  }
  document.getElementById("q-stage").value = q.stage_id;
  document.getElementById("q-order").value = q.order_index || 1;
  document.getElementById("q-points").value = q.points || 20;

  if (qt === "multiple_choice" || qt === "fill_blank") {
    document.getElementById("q-prompt-choice").value = q.prompt || "";
    const choices = q.choices || [];
    for (let i = 1; i <= 4; i++) {
      document.getElementById(`choice-${i}`).value = choices[i - 1] || "";
    }
    syncCorrectDropdown(q.correct_answer || "");
    document.getElementById("q-explanation-choice").value = q.explanation || "";
  } else if (qt === "word_order") {
    document.getElementById("q-prompt-wo").value = q.prompt || "";
    wordTiles = [...(q.choices || [])];
    renderWordTiles();
    document.getElementById("wo-correct-answer").value = q.correct_answer || wordTiles.join(" | ");
    document.getElementById("q-explanation-wo").value = q.explanation || "";
  } else if (qt === "typing") {
    document.getElementById("q-prompt-typing").value = q.prompt || "";
    document.getElementById("typing-main-answer").value = q.correct_answer || "";
    const alts = (q.choices || []).filter(c => c !== q.correct_answer);
    document.getElementById("typing-alt-answers").value = alts.join(", ");
    document.getElementById("q-explanation-typing").value = q.explanation || "";
  }

  renderLivePreview();
  document.getElementById("q-cancel-btn").classList.remove("hidden");
  window.scrollTo({ top: 0, behavior: "smooth" });
}

function resetQForm() {
  document.getElementById("q-form-title").textContent = "เพิ่มข้อคำถามใหม่";
  document.getElementById("q-id").value = "";
  document.getElementById("q-order").value = "1";
  document.getElementById("q-points").value = "20";

  document.getElementById("q-prompt-choice").value = "";
  for (let i = 1; i <= 4; i++) document.getElementById(`choice-${i}`).value = "";
  syncCorrectDropdown("");
  document.getElementById("q-explanation-choice").value = "";

  document.getElementById("q-prompt-wo").value = "";
  document.getElementById("wo-sentence-input").value = "";
  document.getElementById("wo-add-tile").value = "";
  wordTiles = [];
  renderWordTiles();
  document.getElementById("q-explanation-wo").value = "";

  document.getElementById("q-prompt-typing").value = "";
  document.getElementById("typing-main-answer").value = "";
  document.getElementById("typing-alt-answers").value = "";
  document.getElementById("q-explanation-typing").value = "";

  document.getElementById("q-cancel-btn").classList.add("hidden");
  renderLivePreview();
}

async function saveQuestion() {
  const id = document.getElementById("q-id").value;
  const stageVal = parseInt(document.getElementById("q-stage").value);
  if (!stageVal) {
    return showToast("กรุณาเลือกด่านย่อยก่อนบันทึกคำถาม", true);
  }

  const qType = document.getElementById("q-type").value;
  let prompt = "";
  let choices = [];
  let correctAnswer = "";
  let explanation = null;

  if (qType === "multiple_choice" || qType === "fill_blank") {
    prompt = document.getElementById("q-prompt-choice").value.trim();
    choices = getChoiceInputs();
    correctAnswer = document.getElementById("q-correct-select").value.trim();
    explanation = document.getElementById("q-explanation-choice").value.trim() || null;
  } else if (qType === "word_order") {
    prompt = document.getElementById("q-prompt-wo").value.trim();
    choices = [...wordTiles];
    correctAnswer = document.getElementById("wo-correct-answer").value.trim() || choices.join(" | ");
    explanation = document.getElementById("q-explanation-wo").value.trim() || null;
  } else if (qType === "typing") {
    prompt = document.getElementById("q-prompt-typing").value.trim();
    correctAnswer = document.getElementById("typing-main-answer").value.trim();
    const alts = document.getElementById("typing-alt-answers").value
      .split(",")
      .map(s => s.trim())
      .filter(Boolean);
    choices = correctAnswer ? [correctAnswer, ...alts.filter(a => a !== correctAnswer)] : alts;
    explanation = document.getElementById("q-explanation-typing").value.trim() || null;
  }

  const payload = {
    stage_id: stageVal,
    order_index: parseInt(document.getElementById("q-order").value) || 1,
    question_type: qType,
    prompt,
    choices,
    correct_answer: correctAnswer,
    explanation,
    points: parseInt(document.getElementById("q-points").value) || 20,
  };

  const url = id ? `${API_BASE}/questions/${id}` : `${API_BASE}/questions`;
  const method = id ? "PUT" : "POST";
  const res = await fetch(url, { method, headers: authHeaders(), body: JSON.stringify(payload) });
  const data = await res.json();
  if (res.ok) {
    showToast(data.message || "บันทึกคำถามลงฐานข้อมูลสำเร็จ");
    resetQForm();
    await loadQuestions();
    await loadChaptersAndStages();
  } else {
    showToast(data.detail || "บันทึกไม่สำเร็จ", true);
  }
}

async function deleteQuestion(id) {
  if (!confirm("ยืนยันการลบคำถาม ID: " + id + " ?")) return;
  const res = await fetch(`${API_BASE}/questions/${id}`, { method: "DELETE", headers: authHeaders() });
  const data = await res.json();
  if (res.ok) {
    showToast(data.message || "ลบคำถามสำเร็จ");
    await loadQuestions();
    await loadChaptersAndStages();
  } else {
    showToast(data.detail || "ลบไม่สำเร็จ", true);
  }
}

function renderChaptersTable() {
  const tbody = document.getElementById("chapters-tbody");
  tbody.innerHTML = chaptersCache.map(c => `
    <tr>
      <td><strong>บทที่ ${c.chapter_number}</strong></td>
      <td>${escapeHtml(c.title)}<br><small style="color:var(--muted)">${escapeHtml(c.description)}</small></td>
      <td>${escapeHtml(c.intro_3d_scene_key || "-")} (${c.intro_3d_duration_sec ?? "-"}s)</td>
      <td>${c.stage_count} ด่าน (แนะนำ 5–10)</td>
      <td><span class="badge ${c.is_active ? 'badge-active' : 'badge-ban'}">${c.is_active ? 'เปิดใช้งาน' : 'ปิด'}</span></td>
      <td><button class="btn-sm" onclick="openChapterEdit(${c.id})">แก้ไขบท</button></td>
    </tr>
  `).join("");
}

function openChapterEdit(id) {
  const c = chaptersCache.find(item => item.id === id);
  if (!c) return;
  document.getElementById("chap-edit-title").textContent = `แก้ไขบทที่ ${c.chapter_number}`;
  document.getElementById("chap-id").value = c.id;
  document.getElementById("chap-title").value = c.title;
  document.getElementById("chap-scene-key").value = c.intro_3d_scene_key || "";
  document.getElementById("chap-duration").value = c.intro_3d_duration_sec || 15;
  document.getElementById("chap-active").value = String(c.is_active);
  document.getElementById("chap-desc").value = c.description || "";
  document.getElementById("chapter-edit-box").classList.remove("hidden");
}

function closeChapterEdit() {
  document.getElementById("chapter-edit-box").classList.add("hidden");
}

async function saveChapter() {
  const id = document.getElementById("chap-id").value;
  const payload = {
    title: document.getElementById("chap-title").value.trim(),
    intro_3d_scene_key: document.getElementById("chap-scene-key").value.trim() || null,
    intro_3d_duration_sec: parseInt(document.getElementById("chap-duration").value) || null,
    is_active: document.getElementById("chap-active").value === "true",
    description: document.getElementById("chap-desc").value.trim() || null,
  };
  const res = await fetch(`${API_BASE}/chapters/${id}`, {
    method: "PUT", headers: authHeaders(), body: JSON.stringify(payload)
  });
  const data = await res.json();
  if (res.ok) {
    showToast(data.message || "อัปเดตบทเรียนสำเร็จ");
    closeChapterEdit();
    await loadChaptersAndStages();
    await loadQuestions();
  } else {
    showToast(data.detail || "อัปเดตบทไม่สำเร็จ", true);
  }
}

function renderStagesTable() {
  const tbody = document.getElementById("stages-tbody");
  tbody.innerHTML = stagesCache.map(s => `
    <tr>
      <td>${s.id}</td>
      <td>บทที่ ${s.chapter_number ?? "-"}</td>
      <td>ด่านที่ ${s.stage_number}</td>
      <td>${escapeHtml(s.title)}${s.instruction ? `<br><small style="color:var(--muted)">${escapeHtml(s.instruction)}</small>` : ""}</td>
      <td>${s.question_count} ข้อ</td>
      <td>${s.reward_score}</td>
      <td><span class="badge ${s.is_active ? 'badge-active' : 'badge-ban'}">${s.is_active ? 'เปิด' : 'ปิด'}</span></td>
      <td>
        <button class="btn-sm" onclick="editStageById(${s.id})">แก้ไข</button>
        <button class="btn-danger btn-sm" onclick="deleteStage(${s.id}, '${escapeHtml(s.title)}')">ลบ</button>
      </td>
    </tr>
  `).join("") || `<tr><td colspan="8" style="color:var(--muted);text-align:center;">ยังไม่มีด่านย่อยในระบบ</td></tr>`;
}

function editStageById(id) {
  const s = stagesCache.find(item => item.id === id);
  if (!s) return;
  document.getElementById("stage-form-title").textContent = `แก้ไขด่าน ID: ${s.id}`;
  document.getElementById("stage-id").value = s.id;
  document.getElementById("st-chapter").value = s.chapter_id;
  document.getElementById("st-number").value = s.stage_number;
  document.getElementById("st-title").value = s.title;
  document.getElementById("st-reward").value = s.reward_score;
  document.getElementById("st-instruction").value = s.instruction || "";
  document.getElementById("st-active").value = String(s.is_active);
  document.getElementById("st-cancel-btn").classList.remove("hidden");
}

function resetStageForm() {
  document.getElementById("stage-form-title").textContent = "เพิ่ม / แก้ไขด่านย่อย (กำหนด 5–10 ด่านต่อบท)";
  document.getElementById("stage-id").value = "";
  document.getElementById("st-number").value = "1";
  document.getElementById("st-title").value = "";
  document.getElementById("st-reward").value = "100";
  document.getElementById("st-instruction").value = "";
  document.getElementById("st-active").value = "true";
  document.getElementById("st-cancel-btn").classList.add("hidden");
}

async function saveStage() {
  const id = document.getElementById("stage-id").value;
  const payload = {
    chapter_id: parseInt(document.getElementById("st-chapter").value),
    stage_number: parseInt(document.getElementById("st-number").value) || 1,
    title: document.getElementById("st-title").value.trim(),
    reward_score: parseInt(document.getElementById("st-reward").value) || 100,
    instruction: document.getElementById("st-instruction").value.trim() || null,
    is_active: document.getElementById("st-active").value === "true",
  };
  const url = id ? `${API_BASE}/stages/${id}` : `${API_BASE}/stages`;
  const method = id ? "PUT" : "POST";
  const res = await fetch(url, { method, headers: authHeaders(), body: JSON.stringify(payload) });
  const data = await res.json();
  if (res.ok) {
    showToast(data.message || "บันทึกด่านสำเร็จ");
    resetStageForm();
    await loadChaptersAndStages();
    await loadQuestions();
  } else {
    showToast(data.detail || "บันทึกด่านไม่สำเร็จ", true);
  }
}

async function deleteStage(id, title) {
  if (!confirm(`ยืนยันการลบด่าน "${title}" และคำถามภายในด่านนี้?`)) return;
  const res = await fetch(`${API_BASE}/stages/${id}`, { method: "DELETE", headers: authHeaders() });
  const data = await res.json();
  if (res.ok) {
    showToast(data.message || "ลบด่านสำเร็จ");
    await loadChaptersAndStages();
    await loadQuestions();
  } else {
    showToast(data.detail || "ลบด่านไม่สำเร็จ", true);
  }
}

async function loadUsers() {
  const res = await fetch(API_BASE + "/users", { headers: authHeaders() });
  if (!res.ok) return;
  const users = await res.json();
  const tbody = document.getElementById("users-tbody");
  tbody.innerHTML = users.map(u => {
    const profileInfo = (u.energy !== null && u.energy !== undefined)
      ? `พลังงาน: ${u.energy} · ไฟต่อเนื่อง: ${u.streak_days ?? 0} วัน`
      : "-";
    return `
      <tr>
        <td>${u.id}</td>
        <td><strong>${escapeHtml(u.username)}</strong>${u.display_name ? `<br><small style="color:var(--muted)">${escapeHtml(u.display_name)}</small>` : ""}</td>
        <td>${escapeHtml(u.email)}</td>
        <td><span class="badge ${u.role_name === 'admin' ? 'badge-admin' : 'badge-user'}">${escapeHtml(u.role_name)}</span></td>
        <td><span class="badge ${u.is_active ? 'badge-active' : 'badge-ban'}">${u.is_active ? 'ปกติ' : 'ถูกระงับ'}</span></td>
        <td><small>${profileInfo}</small></td>
        <td>
          <button class="btn-sm" onclick="toggleRole(${u.id}, ${u.role_id})">สลับสิทธิ์</button>
          <button class="btn-sm btn-warn" onclick="toggleActive(${u.id}, ${!u.is_active})">${u.is_active ? 'ระงับ' : 'ปลดระงับ'}</button>
          <button class="btn-danger btn-sm" onclick="deleteUser(${u.id}, '${escapeHtml(u.username)}')">ลบ</button>
        </td>
      </tr>
    `;
  }).join("") || `<tr><td colspan="7" style="color:var(--muted);text-align:center;">ยังไม่มีบัญชีผู้ใช้</td></tr>`;
}

async function createUser() {
  const payload = {
    username: document.getElementById("new-u-username").value.trim(),
    email: document.getElementById("new-u-email").value.trim() || null,
    password: document.getElementById("new-u-password").value,
    role_id: parseInt(document.getElementById("new-u-role").value) || 1,
    is_active: true,
  };
  const res = await fetch(API_BASE + "/users", {
    method: "POST", headers: authHeaders(), body: JSON.stringify(payload)
  });
  const data = await res.json();
  if (res.ok) {
    showToast(data.message || "สร้างบัญชีสำเร็จ");
    document.getElementById("new-u-username").value = "";
    document.getElementById("new-u-email").value = "";
    document.getElementById("new-u-password").value = "";
    document.getElementById("new-u-role").value = "1";
    await loadUsers();
  } else {
    showToast(data.detail || "สร้างบัญชีไม่สำเร็จ", true);
  }
}

async function toggleRole(userId, currentRoleId) {
  const newRole = currentRoleId === 2 ? 1 : 2;
  const res = await fetch(`${API_BASE}/users/${userId}`, {
    method: "PATCH", headers: authHeaders(), body: JSON.stringify({ role_id: newRole })
  });
  const data = await res.json();
  if (res.ok) {
    showToast("อัปเดตสิทธิ์เรียบร้อย");
    await loadUsers();
  } else {
    showToast(data.detail || "เปลี่ยนสิทธิ์ไม่สำเร็จ", true);
  }
}

async function toggleActive(userId, newStatus) {
  const res = await fetch(`${API_BASE}/users/${userId}`, {
    method: "PATCH", headers: authHeaders(), body: JSON.stringify({ is_active: newStatus })
  });
  const data = await res.json();
  if (res.ok) {
    showToast("อัปเดตสถานะบัญชีเรียบร้อย");
    await loadUsers();
  } else {
    showToast(data.detail || "อัปเดตสถานะไม่สำเร็จ", true);
  }
}

async function deleteUser(userId, username) {
  if (!confirm(`ยืนยันการลบบัญชี "${username}" ?`)) return;
  const res = await fetch(`${API_BASE}/users/${userId}`, { method: "DELETE", headers: authHeaders() });
  const data = await res.json();
  if (res.ok) {
    showToast(data.message || "ลบบัญชีสำเร็จ");
    await loadUsers();
  } else {
    showToast(data.detail || "ลบบัญชีไม่สำเร็จ", true);
  }
}

if (token) initDashboard();
</script>
</body>
</html>
"""