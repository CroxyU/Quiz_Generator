import os
import json
import shutil
import uuid
import base64
import hashlib
import hmac
import secrets
import time
import random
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

# Подпись токенов авторизации. В .env желательно задать постоянный AUTH_SECRET_KEY.
AUTH_SECRET_KEY = os.getenv("AUTH_SECRET_KEY")
if not AUTH_SECRET_KEY:
    AUTH_SECRET_KEY = secrets.token_urlsafe(32)
    print(
        "ВНИМАНИЕ: AUTH_SECRET_KEY не задан. Создан временный ключ; "
        "после перезапуска сервера пользователям потребуется войти снова. "
        "Добавьте AUTH_SECRET_KEY в .env."
    )

ACCESS_TOKEN_TTL_SECONDS = 7 * 24 * 60 * 60  # 7 дней


def create_access_token(user_id: int) -> str:
    """Создаёт подписанный токен без сторонней JWT-зависимости."""
    expires_at = int(time.time()) + ACCESS_TOKEN_TTL_SECONDS
    payload = f"{user_id}:{expires_at}"
    payload_encoded = base64.urlsafe_b64encode(payload.encode()).decode().rstrip("=")
    signature = hmac.new(
        AUTH_SECRET_KEY.encode(), payload_encoded.encode(), hashlib.sha256
    ).hexdigest()
    return f"{payload_encoded}.{signature}"


def get_user_id_from_token(token: str) -> Optional[int]:
    """Проверяет подпись и срок действия токена; возвращает ID пользователя."""
    try:
        payload_encoded, provided_signature = token.split(".", 1)
        expected_signature = hmac.new(
            AUTH_SECRET_KEY.encode(), payload_encoded.encode(), hashlib.sha256
        ).hexdigest()

        if not hmac.compare_digest(provided_signature, expected_signature):
            return None

        padding = "=" * (-len(payload_encoded) % 4)
        payload = base64.urlsafe_b64decode(payload_encoded + padding).decode()
        user_id_text, expires_at_text = payload.split(":", 1)
        user_id = int(user_id_text)
        expires_at = int(expires_at_text)

        if user_id <= 0 or expires_at <= int(time.time()):
            return None

        return user_id
    except (ValueError, TypeError, UnicodeDecodeError):
        return None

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
QWEN_API_KEY = os.getenv("GROQ_API_KEY")
if not QWEN_API_KEY:
    print("\nВНИМАНИЕ: Ключ QWEN_API_KEY не найден в .env!")
    print("Генерация карточек работать не будет.\n")
    llm_client = None
else:
    llm_client = OpenAI(api_key=QWEN_API_KEY, base_url="https://api.groq.com/openai/v1")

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

async def get_current_user(
    request: Request,
    db: AsyncSession = Depends(get_db)
):
    auth_header = request.headers.get("Authorization", "")
    scheme, _, token = auth_header.partition(" ")

    if scheme.lower() != "bearer" or not token.strip():
        raise HTTPException(
            status_code=401,
            detail="Требуется авторизация. Войдите в аккаунт.",
            headers={"WWW-Authenticate": "Bearer"}
        )

    user_id = get_user_id_from_token(token.strip())
    if user_id is None:
        raise HTTPException(
            status_code=401,
            detail="Токен недействителен или истёк. Войдите снова.",
            headers={"WWW-Authenticate": "Bearer"}
        )

    user = await db.get(User, user_id)
    if not user:
        raise HTTPException(
            status_code=401,
            detail="Пользователь не найден. Войдите снова.",
            headers={"WWW-Authenticate": "Bearer"}
        )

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
    
    return {"token": create_access_token(new_user.id), "user": {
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
        
    return {"token": create_access_token(user.id), "user": {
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
async def get_me(user: User = Depends(get_current_user)):
    return {
        "user": {
            "id": user.id,
            "username": user.username,
            "email": user.email,
            "name": user.name,
            "directions": json.loads(user.directions) if user.directions else []
        }
    }
def normalize_optional_bool(value, field_name: str):
    """Преобразует ответы модели вроде «Да»/«Нет» в bool для SQLite."""
    if value is None:
        return None
    if isinstance(value, bool):
        return value
    if isinstance(value, int) and value in (0, 1):
        return bool(value)
    if isinstance(value, str):
        normalized = value.strip().casefold()
        true_values = {"да", "yes", "true", "1", "верно", "истина"}
        false_values = {"нет", "no", "false", "0", "неверно", "ложь"}
        if normalized in true_values:
            return True
        if normalized in false_values:
            return False
    raise ValueError(
        f"Поле {field_name} должно быть true/false или Да/Нет, получено: {value!r}"
    )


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
    - ОБЯЗАТЕЛЬНО возвращай graph.edges как массив, даже если он пустой.
    - Для каждой обоснованной связи между понятиями добавляй объект
      {"source": "id", "target": "id", "relation": "RELATES_TO"}.
    - Не заменяй ключ edges на relations, connections или другие названия.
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
            model="openai/gpt-oss-120b",
            messages=[
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": user_prompt}
            ],
            response_format={"type": "json_object"},
            temperature=0,
            reasoning_effort="medium"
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

        nodes = graph_data.get("nodes")
        if not isinstance(nodes, list):
            raise ValueError("Отсутствует список узлов")

        # Некоторые модели называют рёбра relations/connections или
        # вовсе пропускают пустой массив. Нормализуем это к graph.edges.
        edges = graph_data.get("edges")
        if edges is None:
            edges = graph_data.get(
                "relations",
                graph_data.get(
                    "connections",
                    graph_data.get("links", result.get("edges", result.get("relations", [])))
                )
            )
        if not isinstance(edges, list):
            raise ValueError("Поле graph.edges должно быть списком")
        graph_data["edges"] = edges

        # Не сохраняем ссылки на несуществующие узлы.
        node_ids = {
            node.get("id") for node in nodes
            if isinstance(node, dict) and isinstance(node.get("id"), str)
        }
        normalized_edges = []
        for edge in edges:
            if not isinstance(edge, dict):
                continue
            source = edge.get("source")
            target = edge.get("target")
            if source in node_ids and target in node_ids:
                normalized_edges.append({
                    "source": source,
                    "target": target,
                    "relation": edge.get("relation", "RELATES_TO")
                })
        graph_data["edges"] = normalized_edges

        if not isinstance(cards_data, list):
            raise ValueError("Отсутствует список карточек")

        # SQLAlchemy Boolean не принимает строки «Да»/«Нет».
        # Приводим значения к настоящим bool до сохранения в БД.
        for card_data in cards_data:
            if not isinstance(card_data, dict):
                raise ValueError("Каждая карточка должна быть JSON-объектом")
            card_data["truth"] = normalize_optional_bool(
                card_data.get("truth"), "truth"
            )
            card_data["yes"] = normalize_optional_bool(
                card_data.get("yes"), "yes"
            )

    except Exception as e:
        print(f"Ошибка генерации LLM: {repr(e)}")
        raise HTTPException(
            status_code=500,
            detail="Ошибка генерации или обработки ответа ИИ"
        )

    # Сохраняем сгенерированный набор и граф.
    new_set = FlashcardSet(
        user_id=user.id,
        title=title,
        subject=subject,
        source="Вставленный текст",
        graph_data=json.dumps(graph_data, ensure_ascii=False)
    )

    try:
        db.add(new_set)
        await db.flush()  # Получаем new_set.id до сохранения карточек.

        for card_data in cards_data:
            db.add(Card(
                set_id=new_set.id,
                type=card_data.get("type"),
                q=card_data.get("q"),
                a=card_data.get("a"),
                options_json=(
                    json.dumps(card_data["options"], ensure_ascii=False)
                    if card_data.get("options") is not None else None
                ),
                correct=card_data.get("correct"),
                truth=card_data.get("truth"),
                yes=card_data.get("yes"),
                why=card_data.get("why")
            ))

        await db.commit()
        await db.refresh(new_set)
    except Exception as e:
        await db.rollback()
        print(f"Ошибка сохранения набора: {repr(e)}")
        raise HTTPException(
            status_code=500,
            detail="ИИ сформировал результат, но не удалось сохранить набор"
        )

    return {
        "set_id": new_set.id,
        "graph": graph_data,
        "cards": cards_data
    }

@app.get("/api/sets", response_model=List[SetResponse])
async def get_sets(db: AsyncSession = Depends(get_db), user: User = Depends(get_current_user)):
    stmt = select(FlashcardSet).where(FlashcardSet.user_id == user.id)
    result = await db.execute(stmt)
    sets = result.scalars().all()
    return [{"id": s.id, "title": s.title, "subject": s.subject, "source": s.source, "created_at": s.created_at, "learned": 0} for s in sets]

@app.get("/api/sets/{set_id}")
async def get_set_detail(set_id: int, db: AsyncSession = Depends(get_db), user: User = Depends(get_current_user)):
    set_stmt = select(FlashcardSet).where(
        FlashcardSet.id == set_id,
        FlashcardSet.user_id == user.id
    )
    set_result = await db.execute(set_stmt)
    set_obj = set_result.scalar_one_or_none()
    if not set_obj:
        # Не раскрываем, существует ли чужой набор.
        raise HTTPException(status_code=404, detail="Набор не найден")
    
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
@app.delete("/api/sets/{set_id}")
async def delete_set(
    set_id: int,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user)
):
    # Удаляем только набор текущего пользователя.
    stmt = select(FlashcardSet).where(
        FlashcardSet.id == set_id,
        FlashcardSet.user_id == user.id
    )
    result = await db.execute(stmt)
    set_obj = result.scalar_one_or_none()

    if not set_obj:
        raise HTTPException(status_code=404, detail="Набор не найден")

    try:
        # Связь FlashcardSet.cards настроена с cascade="all, delete-orphan",
        # поэтому SQLAlchemy также удалит все карточки этого набора.
        await db.delete(set_obj)
        await db.commit()
    except Exception as e:
        await db.rollback()
        print(f"Ошибка удаления набора {set_id}: {repr(e)}")
        raise HTTPException(
            status_code=500,
            detail="Не удалось удалить набор"
        )

    return {
        "message": "Набор и связанные карточки успешно удалены",
        "set_id": set_id
    }

app.mount("/static", StaticFiles(directory="frontend"), name="static")
@app.get("/")
async def root():
    return FileResponse("frontend/index.html")

@app.post("/api/sets/{set_id}/quiz")
async def start_quiz(
    set_id: int,
    request: Request,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user)
):
    data = await request.json()
    counts = data.get("counts", {})

    if not isinstance(counts, dict):
        raise HTTPException(status_code=400, detail="Поле counts должно быть объектом")

    # Проверяем, что набор принадлежит текущему пользователю.
    set_stmt = select(FlashcardSet).where(
        FlashcardSet.id == set_id,
        FlashcardSet.user_id == user.id
    )
    set_result = await db.execute(set_stmt)
    set_obj = set_result.scalar_one_or_none()
    if not set_obj:
        raise HTTPException(status_code=404, detail="Набор не найден")

    stmt = select(Card).where(Card.set_id == set_id)
    result = await db.execute(stmt)
    all_cards = result.scalars().all()

    if not all_cards:
        raise HTTPException(status_code=404, detail="В этом наборе нет карточек")

    if not counts:
        # Если фильтр не передан, возвращаем все карточки.
        cards_to_return = list(all_cards)
    else:
        # counts задаёт точное количество карточек каждого типа.
        for card_type, amount in counts.items():
            if (
                not isinstance(card_type, str)
                or not isinstance(amount, int)
                or isinstance(amount, bool)
                or amount < 0
            ):
                raise HTTPException(
                    status_code=400,
                    detail="Количество карточек должно быть неотрицательным целым числом"
                )

        cards_to_return = []
        for card_type, amount in counts.items():
            type_cards = [card for card in all_cards if card.type == card_type]
            random.shuffle(type_cards)
            cards_to_return.extend(type_cards[:amount])

    random.shuffle(cards_to_return)

    return {
        "cards": [{
            "id": c.id, "type": c.type, "q": c.q, "a": c.a,
            "options": json.loads(c.options_json) if c.options_json else None,
            "correct": c.correct, "truth": c.truth, "yes": c.yes, "why": c.why
        } for c in cards_to_return]
    }

