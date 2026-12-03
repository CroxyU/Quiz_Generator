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
    llm_client = OpenAI(api_key=QWEN_API_KEY, base_url="https://qwen.aikit.club/v1")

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

    system_prompt = """
    Ты — ИИ-методист. Проанализируй учебный конспект.

    Твоя задача:
    1. Выделить ключевые понятия и темы.
    2. Построить граф взаимосвязей между ними.
    3. Сгенерировать учебные карточки для проверки знаний.

    Верни строго один JSON-объект. Не добавляй Markdown,
    пояснения или текст за пределами JSON.

    Структура JSON:

    {
        "graph": {
            "nodes": [
                {
                    "id": "уникальный идентификатор",
                    "label": "Название понятия",
                    "type": "Concept"
                }
            ],
            "edges": [
                {
                    "source": "id исходного узла",
                    "target": "id целевого узла",
                    "relation": "RELATES_TO"
                }
            ]
        },
        "cards": [
            {
                "type": "def",
                "q": "Вопрос",
                "a": "Ответ",
                "options": null,
                "correct": null,
                "truth": null,
                "yes": null,
                "why": "Пояснение"
            }
        ]
    }

    Допустимые типы узлов:
    Concept, Formula, Quantity, Definition.

    Допустимые отношения:
    RELATES_TO, DEFINED_AS, PART_OF, MEASURED_IN, EQUAL_TO.

    Допустимые типы карточек:
    def, choice, stmt, tf, yn.

    Правила:
    - ID каждого узла должен быть уникальным.
    - Все source и target должны ссылаться на существующие узлы.
    - Не придумывай информацию, отсутствующую в конспекте.
    - Для карточек def заполняй a.
    - Для choice заполняй options и correct (индекс правильного ответа, начиная с 0).
    - Для tf заполняй truth.
    - Для yn заполняй yes.
    - Для stmt используй q и why.
    - Неиспользуемые поля карточек заполняй null.
    - Количество карточек должно соответствовать запросу.
    """

    user_prompt = f"""
    Создай граф и карточки по следующему конспекту.

    Требуемое количество карточек:
    {json.dumps(counts, ensure_ascii=False)}

    Текст конспекта:
    {text}
    """

    try:
        response = llm_client.chat.completions.create(
            model="qwen4-max",
            messages=[
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": user_prompt}
            ],
            response_format={"type": "json_object"},
            temperature=0,
            reasoning_effort="none"
        )

        raw = response.choices[0].message.content or ""

        # Сначала пробуем прочитать весь ответ
        try:
            result = json.loads(raw)
        except json.JSONDecodeError:
            # Если модель добавила лишний текст или Markdown,
            # ищем JSON-объект внутри ответа
            start = raw.find("{")

            if start == -1:
                raise ValueError("JSON-объект не найден в ответе модели")

            result, _ = json.JSONDecoder().raw_decode(raw[start:])

        # Проверяем структуру результата
        if not isinstance(result, dict):
            raise ValueError("Ответ модели не является объектом")

        graph_data = result.get("graph")
        cards_data = result.get("cards")

        if not isinstance(graph_data, dict):
            raise ValueError("Отсутствует корректный граф")

        if not isinstance(graph_data.get("nodes"), list):
            raise ValueError("Отсутствует список узлов")

        if not isinstance(graph_data.get("edges"), list):
            raise ValueError("Отсутствует список связей")

        if not isinstance(cards_data, list):
            raise ValueError("Отсутствует список карточек")

    except Exception as e:
        print(f"Ошибка генерации LLM: {repr(e)}")
        raise HTTPException(
            status_code=500,
            detail="Ошибка генерации или обработки ответа ИИ"
        )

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