import os
import json
import shutil
import uuid
from typing import List, Optional
from datetime import datetime
from contextlib import asynccontextmanager
from fastapi.staticfiles import StaticFiles
from fastapi.responses import FileResponse
from fastapi import FastAPI, HTTPException, Depends, UploadFile, File, Request
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel, Field
from passlib.context import CryptContext
from sqlalchemy.ext.asyncio import create_async_engine, AsyncSession, async_sessionmaker
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, relationship
from sqlalchemy import String, Integer, ForeignKey, Text, Boolean, select
from openai import OpenAI
from dotenv import load_dotenv, find_dotenv
load_dotenv(find_dotenv())

try:
    from ai.OCR import OCR_API
except ImportError:
    print("ВНИМАНИЕ: Файл OCR.py не найден. OCR не будет работать.")
    def OCR_API(file_path: str): return "Тестовый текст, так как OCR.py не найден."
DATABASE_URL = "sqlite+aiosqlite:///./education.db"
engine = create_async_engine(DATABASE_URL, echo=False)
AsyncSessionLocal = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)

class Base(DeclarativeBase):
    pass
class User(Base):
    __tablename__ = "users"
    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
    username: Mapped[str] = mapped_column(String(50), unique=True, index=True)
    email: Mapped[str] = mapped_column(String(100), unique=True, index=True)
    password_hash: Mapped[str] = mapped_column(String(255))
    name: Mapped[Optional[str]] = mapped_column(String(100), nullable=True)
    directions: Mapped[str] = mapped_column(Text, default="[]") 
    created_at: Mapped[datetime] = mapped_column(default=datetime.utcnow)
    sets: Mapped[List["FlashcardSet"]] = relationship(back_populates="owner", cascade="all, delete-orphan")

class FlashcardSet(Base):
    __tablename__ = "sets"
    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"))
    title: Mapped[str] = mapped_column(String(200))
    subject: Mapped[str] = mapped_column(String(100), default="Другое")
    source: Mapped[str] = mapped_column(String(255), default="Вставленный текст")
    description: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    difficulty: Mapped[str] = mapped_column(String(10), default="medium")
    graph_data: Mapped[str] = mapped_column(Text, default="{}") 
    created_at: Mapped[datetime] = mapped_column(default=datetime.utcnow)
    
    owner: Mapped["User"] = relationship(back_populates="sets")
    cards: Mapped[List["Card"]] = relationship(back_populates="set", cascade="all, delete-orphan")

class Card(Base):
    __tablename__ = "cards"
    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
    set_id: Mapped[int] = mapped_column(ForeignKey("sets.id", ondelete="CASCADE"))
    
    type: Mapped[str] = mapped_column(String(20)) 
    q: Mapped[str] = mapped_column(Text) 
    a: Mapped[Optional[str]] = mapped_column(Text, nullable=True) 
    options_json: Mapped[Optional[str]] = mapped_column(Text, nullable=True) 
    correct: Mapped[Optional[int]] = mapped_column(Integer, nullable=True) 
    truth: Mapped[Optional[bool]] = mapped_column(Boolean, nullable=True) 
    yes: Mapped[Optional[bool]] = mapped_column(Boolean, nullable=True) 
    why: Mapped[Optional[str]] = mapped_column(Text, nullable=True) 

    set: Mapped["FlashcardSet"] = relationship(back_populates="cards")
pwd_context = CryptContext(schemes=["bcrypt"], deprecated="auto")

class UserCreate(BaseModel):
    username: str
    email: str
    password: str = Field(min_length=6)
    name: Optional[str] = None

class UserLogin(BaseModel):
    login: str
    password: str

class UserResponse(BaseModel):
    id: int
    username: str
    email: str
    name: Optional[str]
    directions: List[str]

class TokenResponse(BaseModel):
    token: str
    user: UserResponse

class SetCreate(BaseModel):
    title: str
    subject: str = "Другое"
    source: str = "Вставленный текст"
    counts: dict = {}

class CardResponse(BaseModel):
    id: int
    type: str
    q: str
    a: Optional[str] = None
    options: Optional[List[str]] = None
    correct: Optional[int] = None
    truth: Optional[bool] = None
    yes: Optional[bool] = None
    why: Optional[str] = None

class SetResponse(BaseModel):
    id: int
    title: str
    subject: str
    source: str
    created_at: datetime
    learned: int = 0
# SILICONFLOW_API_KEY = os.getenv("SILICONFLOW_API_KEY")
# if not SILICONFLOW_API_KEY:
#     print("\nВНИМАНИЕ: Ключ SILICONFLOW_API_KEY не найден в .env!")
#     print("Генерация карточек работать не будет.\n")
#     llm_client = None
# else:
#     llm_client = OpenAI(api_key=SILICONFLOW_API_KEY, base_url="https://api.siliconflow.com/v1")
QWEN_API_KEY = os.getenv("QWEN_API_KEY")
if not QWEN_API_KEY:
    print("\nВНИМАНИЕ: Ключ QWEN_API_KEY не найден в .env!")
    print("Генерация карточек работать не будет.\n")
    llm_client = None
else:
    llm_client = OpenAI(api_key=QWEN_API_KEY, base_url="https://qwen.aikit.club/v1/chat/completions")

@asynccontextmanager
async def lifespan(app: FastAPI):
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    yield
    await engine.dispose()

app = FastAPI(title="Education Backend", lifespan=lifespan)

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

async def get_db():
    async with AsyncSessionLocal() as session:
        yield session

async def get_current_user(db: AsyncSession = Depends(get_db)):
    stmt = select(User).limit(1)
    result = await db.execute(stmt)
    user = result.scalar_one_or_none()
    if not user:
        user = User(username="testuser", email="test@test.com", password_hash="", name="Студент")
        db.add(user)
        await db.commit()
        await db.refresh(user)
    return user

@app.post("/api/auth/register", response_model=TokenResponse)
async def register(user_data: UserCreate, db: AsyncSession = Depends(get_db)):
    stmt = select(User).where((User.email == user_data.email) | (User.username == user_data.username))
    result = await db.execute(stmt)
    if result.scalar_one_or_none():
        raise HTTPException(status_code=400, detail="Пользователь уже существует")

    new_user = User(
        username=user_data.username,
        email=user_data.email,
        password_hash=pwd_context.hash(user_data.password),
        name=user_data.name or user_data.username
    )
    db.add(new_user)
    await db.commit()
    await db.refresh(new_user)
    
    return {"token": str(new_user.id), "user": {
        "id": new_user.id, "username": new_user.username, "email": new_user.email, 
        "name": new_user.name, "directions": []
    }}

@app.post("/api/auth/login", response_model=TokenResponse)
async def login(data: UserLogin, db: AsyncSession = Depends(get_db)):
    stmt = select(User).where((User.username == data.login) | (User.email == data.login))
    result = await db.execute(stmt)
    user = result.scalar_one_or_none()
    if not user or not pwd_context.verify(data.password, user.password_hash):
        raise HTTPException(status_code=401, detail="Неверный логин или пароль")
        
    return {"token": str(user.id), "user": {
        "id": user.id, "username": user.username, "email": user.email, 
        "name": user.name, "directions": json.loads(user.directions)
    }}

@app.post("/api/ocr")
async def process_ocr(file: UploadFile = File(...)):
    temp_path = f"temp_{uuid.uuid4()}_{file.filename}"
    with open(temp_path, "wb") as buffer:
        shutil.copyfileobj(file.file, buffer)
    
    try:
        print(f"--- НАЧАЛО OCR ДЛЯ ФАЙЛА {file.filename} ---")
        text = OCR_API(temp_path)
        print(f"--- OCR УСПЕШНО ЗАВЕРШЕН. ТЕКСТ: {text[:100]}... ---")
        return {"text": text}
    except Exception as e:
        import traceback
        print("\n!!! ОШИБКА В OCR !!!")
        traceback.print_exc() 
        print("!!!!!!!!!!!!!!!!!!!!!!\n")
        raise HTTPException(status_code=500, detail=f"Ошибка OCR: {str(e)}")
    finally:
        if os.path.exists(temp_path):
            os.remove(temp_path)
@app.get("/api/me")
async def get_me(request: Request, db: AsyncSession = Depends(get_db)):
    auth_header = request.headers.get("Authorization")
    user = None
    
    if auth_header:
        token = auth_header.replace("Bearer ", "").strip()
        if token.isdigit():
            user = await db.get(User, int(token))
            
    if not user:
        user = await get_current_user(db)
        
    return {
        "user": {
            "id": user.id,
            "username": user.username,
            "email": user.email,
            "name": user.name,
            "directions": json.loads(user.directions) if user.directions else []
        }
    }
@app.post("/api/generate")
async def generate_set_from_text(request: Request, db: AsyncSession = Depends(get_db), user: User = Depends(get_current_user)):
    if not llm_client:
        raise HTTPException(status_code=500, detail="Ошибка: API-ключ для ИИ не настроен на сервере.")

    data = await request.json()
    text = data.get("text")
    title = data.get("title", "Новый конспект")
    subject = data.get("subject", "Другое")
    counts = data.get("counts", {"def": 3, "choice": 3, "stmt": 2, "tf": 2, "yn": 2})

    if not text:
        raise HTTPException(status_code=400, detail="Текст пуст")

    system_prompt = f"""Ты — ИИ-методист. Проанализируй текст конспекта.
Верни СТРОГО валидный JSON (без ```json) в таком формате:
{{
  "graph": {{
    "nodes": [{{"id": "string", "label": "string", "type": "Concept|Formula|Quantity|Definition"}}],
    "edges": [{{"source": "id", "target": "id", "relation": "RELATES_TO|DEFINED_AS|PART_OF|MEASURED_IN|EQUAL_TO"}}]
  }},
  "cards": [
    {{
      "type": "def|choice|stmt|tf|yn",
      "q": "Текст вопроса",
      "a": "Текст ответа (только для def)",
      "options": ["Вариант 1", "Вариант 2"], 
      "correct": 0, 
      "truth": true, 
      "yes": true, 
      "why": "Пояснение"
    }}
  ]
}}
Сгенерируй примерно такое количество карточек: {json.dumps(counts, ensure_ascii=False)}.
Текст: {text}
"""

    try:
        response = llm_client.chat.completions.create(
            model="qwen4-max",
            messages=[{"role": "user", "content": system_prompt}],
            temperature=0,
            reasoning_effort="auto",
            response_format={"type": "json_object"}
        )
        raw = response.choices[0].message.content.strip()
        if raw.startswith("```"): raw = raw.strip("`").replace("json", "", 1).strip()
        
        result = json.loads(raw)
        graph_data = result.get("graph", {})
        cards_data = result.get("cards", [])
    except Exception as e:
        print(f"Ошибка LLM: {e}")
        raise HTTPException(status_code=500, detail="Ошибка генерации ИИ")

    new_set = FlashcardSet(
        user_id=user.id, title=title, subject=subject, source="OCR",
        graph_data=json.dumps(graph_data, ensure_ascii=False)
    )
    db.add(new_set)
    await db.flush() 

    for c in cards_data:
        card = Card(
            set_id=new_set.id, type=c.get("type"),
            q=c.get("q"), a=c.get("a"),
            options_json=json.dumps(c.get("options"), ensure_ascii=False) if c.get("options") else None,
            correct=c.get("correct"), truth=c.get("truth"), yes=c.get("yes"), why=c.get("why")
        )
        db.add(card)
    
    await db.commit()
    await db.refresh(new_set)
    
    return {"set_id": new_set.id, "graph": graph_data, "cards": cards_data}

@app.get("/api/sets", response_model=List[SetResponse])
async def get_sets(db: AsyncSession = Depends(get_db), user: User = Depends(get_current_user)):
    stmt = select(FlashcardSet).where(FlashcardSet.user_id == user.id)
    result = await db.execute(stmt)
    sets = result.scalars().all()
    return [{"id": s.id, "title": s.title, "subject": s.subject, "source": s.source, "created_at": s.created_at, "learned": 0} for s in sets]

@app.get("/api/sets/{set_id}")
async def get_set_detail(set_id: int, db: AsyncSession = Depends(get_db), user: User = Depends(get_current_user)):
    set_obj = await db.get(FlashcardSet, set_id)
    if not set_obj: raise HTTPException(404, "Набор не найден")
    
    stmt = select(Card).where(Card.set_id == set_id)
    result = await db.execute(stmt)
    cards = result.scalars().all()
    
    return {
        "set": {"id": set_obj.id, "title": set_obj.title, "graph": json.loads(set_obj.graph_data)},
        "cards": [{
            "id": c.id, "type": c.type, "q": c.q, "a": c.a,
            "options": json.loads(c.options_json) if c.options_json else None,
            "correct": c.correct, "truth": c.truth, "yes": c.yes, "why": c.why
        } for c in cards]
    }
app.mount("/static", StaticFiles(directory="frontend"), name="static")
@app.get("/")
async def root():
    return FileResponse("frontend/index.html")

@app.post("/api/sets/{set_id}/quiz")
async def start_quiz(set_id: int, request: Request, db: AsyncSession = Depends(get_db), user: User = Depends(get_current_user)):
    data = await request.json()
    counts = data.get("counts", {}) 
    stmt = select(Card).where(Card.set_id == set_id)
    result = await db.execute(stmt)
    all_cards = result.scalars().all()
    
    if not all_cards:
        raise HTTPException(status_code=404, detail="В этом наборе нет карточек")
    
        selected_cards = []
        for c in all_cards:
            if counts.get(c.type, 0) > 0:
                selected_cards.append(c)
        cards_to_return = selected_cards
    else:
        cards_to_return = all_cards
    
    import random
    random.shuffle(cards_to_return)
    
    return {
        "cards": [{
            "id": c.id, "type": c.type, "q": c.q, "a": c.a,
            "options": json.loads(c.options_json) if c.options_json else None,
            "correct": c.correct, "truth": c.truth, "yes": c.yes, "why": c.why
        } for c in cards_to_return]
    }