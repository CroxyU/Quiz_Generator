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
import asyncio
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
QWEN_API_KEY = os.getenv("CLAUDE_API_KEY")
if not QWEN_API_KEY:
    print("\nВНИМАНИЕ: Ключ QWEN_API_KEY не найден в .env!")
    print("Генерация карточек работать не будет.\n")
    llm_client = None
else:
    llm_client = OpenAI(api_key=QWEN_API_KEY, base_url="https://vclaude.ru/v1")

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

ALLOWED_PHOTO_EXTENSIONS = {".jpg", ".jpeg", ".jpe", ".png"}

@app.post("/api/ocr")
async def process_ocr(file: UploadFile = File(...)):
    # Принимаем только фото (JPG/PNG); проверка дублирует ограничение на фронтенде.
    ext = os.path.splitext(file.filename or "")[1].lower()
    if ext not in ALLOWED_PHOTO_EXTENSIONS:
        raise HTTPException(status_code=400, detail="Допустимы только фото в формате JPG или PNG")
    temp_path = f"temp_{uuid.uuid4()}{ext}"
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
    raise InvalidGenerationOutput(
        f"Поле {field_name} должно быть true/false или Да/Нет, получено: {value!r}"
    )


ALLOWED_NODE_TYPES = {"Concept", "Formula", "Quantity", "Definition"}
ALLOWED_EDGE_RELATIONS = {
    "RELATES_TO", "DEFINED_AS", "PART_OF", "MEASURED_IN", "EQUAL_TO"
}
ALLOWED_CARD_TYPES = {"def", "choice", "stmt", "tf", "yn"}


class InvalidGenerationOutput(ValueError):
    """Ответ модели получен, но не прошёл прикладную проверку."""


class GenerationTooLong(ValueError):
    """Модель остановилась из-за ограничения выходных токенов."""


def validate_generation_result(result: dict, expected_counts: dict):
    """Проверяет структуру и смысловые ссылки перед записью в БД."""
    if not isinstance(result, dict):
        raise InvalidGenerationOutput("Корень ответа должен быть JSON-объектом")

    graph_data = result.get("graph")
    cards_data = result.get("cards")
    if not isinstance(graph_data, dict):
        raise InvalidGenerationOutput("Поле graph отсутствует или не является объектом")
    if not isinstance(cards_data, list):
        raise InvalidGenerationOutput("Поле cards отсутствует или не является массивом")

    nodes = graph_data.get("nodes")
    edges = graph_data.get("edges")
    if not isinstance(nodes, list):
        raise InvalidGenerationOutput("graph.nodes должен быть массивом")
    if not isinstance(edges, list):
        raise InvalidGenerationOutput("graph.edges должен быть массивом, даже если он пустой")

    node_ids = set()
    for index, node in enumerate(nodes):
        if not isinstance(node, dict):
            raise InvalidGenerationOutput(f"Узел #{index + 1} должен быть объектом")
        node_id = node.get("id")
        label = node.get("label")
        node_type = node.get("type")
        if not isinstance(node_id, str) or not node_id.strip():
            raise InvalidGenerationOutput(f"У узла #{index + 1} отсутствует непустой id")
        if node_id in node_ids:
            raise InvalidGenerationOutput(f"Повторяется id узла: {node_id}")
        if not isinstance(label, str) or not label.strip():
            raise InvalidGenerationOutput(f"У узла {node_id} отсутствует label")
        if not isinstance(node_type, str) or node_type not in ALLOWED_NODE_TYPES:
            raise InvalidGenerationOutput(f"Недопустимый type узла {node_id}: {node_type!r}")
        node_ids.add(node_id)

    for index, edge in enumerate(edges):
        if not isinstance(edge, dict):
            raise InvalidGenerationOutput(f"Связь #{index + 1} должна быть объектом")
        source = edge.get("source")
        target = edge.get("target")
        relation = edge.get("relation")
        if (not isinstance(source, str) or not isinstance(target, str)
                or source not in node_ids or target not in node_ids):
            raise InvalidGenerationOutput(
                f"Связь #{index + 1} ссылается на отсутствующий узел: {source!r} -> {target!r}"
            )
        if not isinstance(relation, str) or relation not in ALLOWED_EDGE_RELATIONS:
            raise InvalidGenerationOutput(
                f"Недопустимое отношение в связи #{index + 1}: {relation!r}"
            )

    actual_counts = {card_type: 0 for card_type in ALLOWED_CARD_TYPES}
    for index, card in enumerate(cards_data):
        if not isinstance(card, dict):
            raise InvalidGenerationOutput(f"Карточка #{index + 1} должна быть объектом")

        card_type = card.get("type")
        question = card.get("q")
        if not isinstance(card_type, str) or card_type not in ALLOWED_CARD_TYPES:
            raise InvalidGenerationOutput(
                f"Недопустимый тип карточки #{index + 1}: {card_type!r}"
            )
        for optional_text_field in ("a", "why"):
            optional_value = card.get(optional_text_field)
            if optional_value is not None and not isinstance(optional_value, str):
                raise InvalidGenerationOutput(
                    f"Поле {optional_text_field} карточки #{index + 1} должно быть строкой или null"
                )
        if not isinstance(question, str) or not question.strip():
            raise InvalidGenerationOutput(f"У карточки #{index + 1} отсутствует вопрос q")
        actual_counts[card_type] += 1

        if card_type == "def":
            if not isinstance(card.get("a"), str) or not card["a"].strip():
                raise InvalidGenerationOutput(f"У карточки def #{index + 1} отсутствует ответ a")
        elif card_type == "choice":
            options = card.get("options")
            correct = card.get("correct")
            if not isinstance(options, list) or len(options) < 2:
                raise InvalidGenerationOutput(
                    f"У карточки choice #{index + 1} должно быть минимум 2 варианта"
                )
            if not all(isinstance(option, str) and option.strip() for option in options):
                raise InvalidGenerationOutput(
                    f"Варианты карточки choice #{index + 1} должны быть непустыми строками"
                )
            if not isinstance(correct, int) or isinstance(correct, bool) or not 0 <= correct < len(options):
                raise InvalidGenerationOutput(
                    f"Индекс correct карточки choice #{index + 1} выходит за границы options"
                )
        elif card_type == "tf":
            card["truth"] = normalize_optional_bool(card.get("truth"), "truth")
            if card["truth"] is None:
                raise InvalidGenerationOutput(f"У карточки tf #{index + 1} отсутствует truth")
        elif card_type == "yn":
            card["yes"] = normalize_optional_bool(card.get("yes"), "yes")
            if card["yes"] is None:
                raise InvalidGenerationOutput(f"У карточки yn #{index + 1} отсутствует yes")
        elif card_type == "stmt":
            if not isinstance(card.get("why"), str) or not card["why"].strip():
                raise InvalidGenerationOutput(
                    f"У карточки stmt #{index + 1} отсутствует пояснение why"
                )

        # Дополнительные булевы поля приводим к типу bool, если они присутствуют.
        if card_type != "tf":
            card["truth"] = normalize_optional_bool(card.get("truth"), "truth")
        if card_type != "yn":
            card["yes"] = normalize_optional_bool(card.get("yes"), "yes")

    for card_type, expected in expected_counts.items():
        actual = actual_counts.get(card_type, 0)
        if actual != expected:
            raise InvalidGenerationOutput(
                f"Ожидалось карточек {card_type}: {expected}, получено: {actual}"
            )

    return graph_data, cards_data


def get_error_message(exc: Exception) -> str:
    """Достаёт короткое описание ошибки API, включая тело ответа, если оно есть."""
    body = getattr(exc, "body", None)
    if isinstance(body, dict):
        error = body.get("error", body)
        if isinstance(error, dict):
            message = error.get("message") or error.get("code")
            if message:
                return str(message)
    return str(exc)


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

    # Groq Structured Outputs: модель gpt-oss-120b поддерживает strict JSON Schema.
    # Все поля обязательны; необязательные значения передаются как null.
    generation_schema = {
        "type": "object",
        "properties": {
            "graph": {
                "type": "object",
                "properties": {
                    "nodes": {
                        "type": "array",
                        "items": {
                            "type": "object",
                            "properties": {
                                "id": {"type": "string"},
                                "label": {"type": "string"},
                                "type": {
                                    "type": "string",
                                    "enum": ["Concept", "Formula", "Quantity", "Definition"]
                                }
                            },
                            "required": ["id", "label", "type"],
                            "additionalProperties": False
                        }
                    },
                    "edges": {
                        "type": "array",
                        "items": {
                            "type": "object",
                            "properties": {
                                "source": {"type": "string"},
                                "target": {"type": "string"},
                                "relation": {
                                    "type": "string",
                                    "enum": [
                                        "RELATES_TO", "DEFINED_AS", "PART_OF",
                                        "MEASURED_IN", "EQUAL_TO"
                                    ]
                                }
                            },
                            "required": ["source", "target", "relation"],
                            "additionalProperties": False
                        }
                    }
                },
                "required": ["nodes", "edges"],
                "additionalProperties": False
            },
            "cards": {
                "type": "array",
                "items": {
                    "type": "object",
                    "properties": {
                        "type": {
                            "type": "string",
                            "enum": ["def", "choice", "stmt", "tf", "yn"]
                        },
                        "q": {"type": "string"},
                        "a": {"anyOf": [{"type": "string"}, {"type": "null"}]},
                        "options": {
                            "anyOf": [
                                {"type": "array", "items": {"type": "string"}},
                                {"type": "null"}
                            ]
                        },
                        "correct": {
                            "anyOf": [{"type": "integer"}, {"type": "null"}]
                        },
                        "truth": {
                            "anyOf": [{"type": "boolean"}, {"type": "null"}]
                        },
                        "yes": {
                            "anyOf": [{"type": "boolean"}, {"type": "null"}]
                        },
                        "why": {"anyOf": [{"type": "string"}, {"type": "null"}]}
                    },
                    "required": [
                        "type", "q", "a", "options", "correct",
                        "truth", "yes", "why"
                    ],
                    "additionalProperties": False
                }
            }
        },
        "required": ["graph", "cards"],
        "additionalProperties": False
    }

    expected_counts = {}
    for card_type in ALLOWED_CARD_TYPES:
        value = counts.get(card_type, 0) if isinstance(counts, dict) else 0
        if not isinstance(value, int) or isinstance(value, bool) or value < 0:
            raise HTTPException(
                status_code=400,
                detail=f"Количество карточек для {card_type} должно быть целым числом >= 0"
            )
        expected_counts[card_type] = value

    # Первая попытка использует строгую JSON Schema. Если проверка ответа
    # не проходит, делаем только одну исправляющую попытку в JSON mode.
    # 429/403/401 не повторяем: повторы не исправят квоту или права доступа.
    max_attempts = 2
    repair_message = ""
    generation_result = None
    last_generation_error = None

    for attempt in range(max_attempts):
        use_strict_schema = (attempt == 0)
        current_user_prompt = user_prompt
        if repair_message:
            current_user_prompt += (
                "\n\nВАЖНО: предыдущая попытка не прошла проверку. "
                f"Исправь конкретную проблему: {repair_message}. "
                "Верни полный результат заново, не пропускай обязательные поля, "
                "не добавляй комментарии вне JSON."
            )

        response_format = (
            {
                "type": "json_schema",
                "json_schema": {
                    "name": "study_graph_and_flashcards",
                    "strict": True,
                    "schema": generation_schema
                }
            }
            if use_strict_schema
            else {"type": "json_object"}
        )

        try:
            response = llm_client.chat.completions.create(
                model="claude-sonnet-5",
                messages=[
                    {"role": "system", "content": system_prompt},
                    {"role": "user", "content": current_user_prompt}
                ],
                response_format=response_format,
                temperature=0,
                # reasoning_format удалён: GPT-OSS через этот вызов его не принимает.
            )

            choice = response.choices[0]
            if choice.finish_reason == "length":
                raise GenerationTooLong(
                    "Модель достигла лимита 900 токенов. Уменьши конспект или число карточек."
                )

            raw = choice.message.content or ""
            if not raw.strip():
                raise InvalidGenerationOutput("Модель вернула пустой ответ")

            result = json.loads(raw)
            graph_data, cards_data = validate_generation_result(result, expected_counts)
            generation_result = (graph_data, cards_data)
            break

        except GenerationTooLong as e:
            # Повтор того же запроса с тем же лимитом почти наверняка снова обрежет JSON.
            raise HTTPException(status_code=422, detail=str(e))

        except Exception as e:
            last_generation_error = e
            status_code = getattr(e, "status_code", None)
            message = get_error_message(e)
            message_lower = message.casefold()

            # Ошибки доступа и лимитов не лечатся повторной генерацией.
            if status_code == 429:
                raise HTTPException(
                    status_code=429,
                    detail="Groq ограничил частоту/объём запросов. Повторите позже; автоматический повтор отключён."
                )
            if status_code in (401, 403):
                raise HTTPException(
                    status_code=502,
                    detail="Groq отклонил доступ к API или модели. Проверьте ключ и разрешения модели."
                )

            is_format_problem = (
                isinstance(e, (json.JSONDecodeError, InvalidGenerationOutput))
                or (status_code == 400 and "failed to validate json" in message_lower)
            )

            if is_format_problem and attempt + 1 < max_attempts:
                repair_message = message[:500]
                print(
                    f"LLM: формат/структура ответа не прошли проверку; "
                    f"выполняю исправляющую попытку {attempt + 2}/{max_attempts}. "
                    f"Причина: {message[:700]}"
                )
                # Даём API небольшую паузу. При 429 повтор всё равно не выполняется.
                await asyncio.sleep(1.5)
                continue

            error_body = getattr(e, "body", None)
            print(f"Ошибка генерации LLM: {repr(e)}")
            if error_body is not None:
                try:
                    print("Подробности ответа Groq:", json.dumps(error_body, ensure_ascii=False)[:3000])
                except TypeError:
                    print("Подробности ответа Groq:", str(error_body)[:3000])

            if isinstance(e, InvalidGenerationOutput) or isinstance(e, json.JSONDecodeError):
                raise HTTPException(
                    status_code=502,
                    detail=f"ИИ дважды вернул результат неверной структуры: {message[:300]}"
                )
            if status_code == 400:
                raise HTTPException(
                    status_code=502,
                    detail="Groq не принял формат генерации даже после резервной попытки. Подробности в логах Backend."
                )
            raise HTTPException(
                status_code=502 if status_code else 500,
                detail="Ошибка генерации ИИ. Подробности — в логах Backend."
            )

    if generation_result is None:
        detail = get_error_message(last_generation_error) if last_generation_error else "Неизвестная ошибка"
        raise HTTPException(status_code=502, detail=f"Не удалось получить корректный результат: {detail[:300]}")

    graph_data, cards_data = generation_result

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

