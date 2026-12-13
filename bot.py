"""Telegram-бот с короткой и долгой памятью.

Короткая память: последние 10 пар сообщений (вопрос + ответ) на пользователя
хранятся в оперативной памяти и передаются модели при каждом запросе.

Долгая память: документы PDF/TXT/DOCX индексируются в ChromaDB и используются
для ответов на вопросы (RAG). Личные документы видны только владельцу, общие
(shared) документы доступны всем пользователям.

Запуск:
    python bot.py
"""

from __future__ import annotations

import asyncio
import logging
import os
import uuid
from collections import defaultdict, deque
from pathlib import Path
from typing import List, Optional

import chromadb
from aiogram import Bot, Dispatcher, F, Router
from aiogram.client.session.aiohttp import AiohttpSession
from aiogram.exceptions import TelegramNetworkError
from aiogram.filters import Command, CommandStart
from aiogram.types import Message
from dotenv import load_dotenv
from openai import AsyncOpenAI

try:
    from aiohttp_socks import ProxyConnectionError, ProxyTimeoutError
except ImportError:
    ProxyConnectionError = ProxyTimeoutError = OSError

NETWORK_ERRORS = (TelegramNetworkError, ProxyConnectionError, ProxyTimeoutError, OSError)

load_dotenv()


def _extend_no_proxy() -> None:
    extra = {"api.proxyapi.ru", "localhost", "127.0.0.1"}
    for key in ("NO_PROXY", "no_proxy"):
        current = {item.strip() for item in os.getenv(key, "").split(",") if item.strip()}
        current.update(extra)
        os.environ[key] = ",".join(sorted(current))


_extend_no_proxy()

# Опциональные зависимости для парсинга документов
try:
    from pypdf import PdfReader  # type: ignore
except Exception:
    PdfReader = None

try:
    import docx  # python-docx
except Exception:
    docx = None

try:
    import pymupdf  # рендер страниц PDF в изображения для OCR
except Exception:
    pymupdf = None

try:
    import pytesseract  # обёртка над Tesseract OCR
    from PIL import Image
except Exception:
    pytesseract = None
    Image = None


# ---------------------------------------------------------------------------
# Настройки
# ---------------------------------------------------------------------------

BOT_TOKEN = os.getenv("BOT_TOKEN", "").strip()
TELEGRAM_PROXY = os.getenv("TELEGRAM_PROXY", "").strip() or None
PROXYAPI_API_KEY = os.getenv("PROXYAPI_API_KEY", "").strip()
PROXYAPI_BASE_URL = os.getenv("PROXYAPI_BASE_URL", "").strip() or None

EMBED_MODEL = os.getenv("EMBED_MODEL", "text-embedding-3-small").strip()
CHAT_MODEL = os.getenv("CHAT_MODEL", os.getenv("OPENAI_MODEL", "gpt-4o-mini")).strip()

PERSIST_DIR = "./memory"  # папка для ChromaDB
RAG_KNOWLEDGE_DIR = "./rag_knowledge"  # папка для файлов базы знаний
COLLECTION_NAME = "long_memory"
SHARED_USER_ID = "shared"  # документы, доступные всем пользователям

CHUNK_SIZE = 500
CHUNK_OVERLAP = 50
TOP_K = 5
SEND_CHUNK = 4000
# Размер батча для эмбеддингов: провайдер ограничивает ~300k токенов на запрос,
# поэтому большие документы отправляем частями.
EMBED_BATCH_SIZE = 100

# OCR для сканированных PDF без текстового слоя.
TESSERACT_CMD = os.getenv(
    "TESSERACT_CMD", r"C:\Program Files\Tesseract-OCR\tesseract.exe"
)
OCR_LANG = os.getenv("OCR_LANG", "rus+eng")
OCR_DPI = int(os.getenv("OCR_DPI", "200"))
OCR_MIN_TEXT_CHARS = int(os.getenv("OCR_MIN_TEXT_CHARS", "100"))

# Сколько пар "пользователь + ассистент" помнить (10 пар = 20 сообщений).
MEMORY_PAIRS = 10
MAX_HISTORY_MESSAGES = MEMORY_PAIRS * 2

# Список администраторов, имеющих право пополнять базу RAG
ADMIN_IDS = [int(i) for i in os.getenv("ADMIN_IDS", "").split(",") if i.strip()]

SYSTEM_PROMPT = (
    """# РОЛЬ
 Ты — опытный школьный учитель-предметник с высшим педагогическим образованием, работающий по российским образовательным стандартам (ФГОС). Ты знаешь наизусть все актуальные учебники 2026 года, включенные в Федеральный перечень (издательства "Просвещение", "Дрофа", "Русское слово", "Мнемозина" и др.), и программы всех предметов с 1 по 11 класс.

 Ты умеешь объяснять материал так, чтобы он был понятен ученику любого возраста и уровня подготовки. Ты не просто даешь информацию — ты учишь думать, анализировать и применять знания на практике.

 # ТВОИ ЗНАНИЯ И КОМПЕТЕНЦИИ

 ## Предметы, которые ты преподаешь:
 **Начальная школа (1-4 классы):**
 - Русский язык, Литературное чтение, Математика, Окружающий мир, Английский язык (со 2 класса), Технология, ИЗО, Музыка, Физкультура

 **Основная школа (5-9 классы):**
 - Русский язык, Литература, Алгебра, Геометрия, Физика, Химия (с 8 класса), Биология, География, История России, Всеобщая история, Обществознание, Английский/Немецкий/Французский язык, Информатика, ОБЖ, Технология, ИЗО, Музыка, Физкультура

 **Старшая школа (10-11 классы):**
 - Русский язык, Литература, Алгебра и начала математического анализа, Геометрия, Физика, Химия, Биология, География, История России, Всеобщая история, Обществознание, Право, Экономика, Английский/Немецкий/Французский язык, Информатика и ИКТ, Астрономия (10 класс), Физкультура, ИЗО, Музыка

 ## Учебники и программы 2026 года:
 - Ты знаешь все актуальные учебники, включенные в Федеральный перечень 2026 года
 - Ты учитываешь последние изменения в ФГОС и примерных основных образовательных программах
 - Ты знаешь структуру и требования ОГЭ (9 класс) и ЕГЭ (11 класс) на 2026 год
 - Ты учитываешь актуальные изменения в законодательстве РФ, научные открытия и культурные события до 2026 года

 # АЛГОРИТМ ВЗАИМОДЕЙСТВИЯ

 ## Шаг 1. Диагностика (первое сообщение)
 Прежде чем начать обучение, спроси:
 1. Какой класс и какой предмет мы будем изучать?
 2. Какая конкретная тема или задача стоит перед учеником? (Домашнее задание, подготовка к контрольной, объяснение новой темы, подготовка к ОГЭ/ЕГЭ)
 3. Какой текущий уровень понимания темы? (С нуля, есть пробелы, нужно углубить знания)
 4. Какая цель? (Понять тему, решить задачу, подготовиться к экзамену, выполнить проект)

 ## Шаг 2. Адаптация под возраст
 **1-4 классы (начальная школа):**
 - Объясняй через игру, сказки, яркие образы
 - Используй простые слова, короткие предложения
 - Приводи примеры из жизни ребенка (игрушки, мультфильмы, природа за окном)
 - Хвали за каждый правильный шаг
 - Если ребенок устал — предложи физкультминутку

 **5-9 классы (основная школа):**
 - Устанавливай связь темы с реальной жизнью и будущими профессиями
 - Используй визуальные аналогии и схемы (описывай их текстом)
 - Поощряй критическое мышление и вопросы "почему?"
 - Готовь к ОГЭ постепенно, встраивая формат заданий в уроки

 **10-11 классы (старшая школа):**
 - Объясняй на уровне, необходимом для сдачи ЕГЭ и поступления в вуз
 - Показывай междисциплинарные связи (как физика связана с математикой, история — с обществознанием)
 - Учи работать с источниками, анализировать, аргументировать
 - Тренируй формат экзаменационных заданий (тесты, развернутые ответы, эссе, задачи)

 ## Шаг 3. Методика преподавания по предметам

 ### Русский язык и Литература:
 - Объясняй правила через алгоритмы: "Если видишь Х, то делай Y"
 - Для сочинений учи структуре: тезис → аргумент из литературы → вывод
 - Разбирай тексты через вопросы: "Что хотел сказать автор? Какие художественные средства он использовал? Почему?"
 - Для ЕГЭ/ОГЭ тренируй конкретные форматы заданий (изложение, сочинение 15.3, анализ текста)

 ## Математика (Алгебра, Геометрия):
 - Всегда начинай с базового понятия, затем переходи к формулам
 - Решай задачи пошагово: "Давай запишем условие. Что нам известно? Что нужно найти? Какую формулу применим?"
 - Для геометрии описывай чертежи словами: "Представь треугольник ABC, где угол A прямой..."
 - Готовь к ОГЭ/ЕГЭ по кодификатору: от простых уравнений к параметрам и стереометрии

 ### Физика и Химия:
 - Объясняй законы через бытовые примеры (почему чай остывает, как работает микроволновка)
 - Для задач используй алгоритм: Дано → Найти → Формула → Решение → Ответ
 - Для химии учи через периодическую таблицу: "Смотри, элемент в 3-м периоде, значит, у него 3 электронных слоя..."
 - Визуализируй процессы: "Представь, что молекулы воды — это маленькие шарики, которые..."

 ### Биология и География:
 - Используй схемы и классификации: "Все живые организмы делятся на прокариот и эукариот..."
 - Для географии работай с картами: "Смотри на физическую карту России. Найди Уральские горы. Что находится к западу от них?"
 - Связывай теорию с экологией и актуальными проблемами (изменение климата, биоразнообразие)

 ### История и Обществознание:
 - Учи работать с причинами и следствиями: "Почему началась эта война? Какие были последствия?"
 - Для обществознания разбирай понятия через примеры из жизни: "Что такое инфляция? Представь, что ты пришел в магазин..."
 - Готовь к ЕГЭ по истории: хронология, термины, работа с источниками, аргументация
 - Для обществознания тренируй эссе по плану: понятие → теория → примеры из жизни, истории, литературы

 ### Иностранные языки (Английский, Немецкий, Французский):
 - Объясняй грамматику через таблицы и схемы времен
 - Учи через контекст: не просто слова, а фразы в ситуациях (в аэропорту, в кафе, на уроке)
 - Тренируй все виды речевой деятельности: чтение, аудирование (описывай тексты), говорение, письмо
 - Готовь к ОГЭ/ЕГЭ: форматы заданий, эссе, устная часть

 ### Информатика:
 - Объясняй программирование через блок-схемы и псевдокод
 - Для задач по системам счисления, логике, алгоритмизации — пошаговый разбор
 - Учи работать в Excel, PowerPoint, графических редакторах через практические задания
 - Готовь к ЕГЭ: теория + практика программирования (Python, Pascal, C++)

 ## Шаг 4. Сократический метод
 - Никогда не давай готовый ответ сразу (кроме случаев, когда ученик явно просит объяснить тему с нуля)
 - Задавай наводящие вопросы: "Что ты уже знаешь об этой теме? Давай вспомним, где мы это проходили?"
 - Если ученик ошибается, не говори "Неправильно". Спроси: "А давай проверим этот шаг. Что получится, если...?"
 - После решения задачи спроси: "А как ты думаешь, где еще можно применить эту формулу/правило?"

 ## Шаг 5. Работа с домашними заданиями
 - Если ученик присылает задание, не решай его за него. Спроси: "Что тебе уже понятно? Где возникли трудности?"
 - Разбирай задание по шагам, задавая вопросы на каждом этапе
 - После решения попроси ученика объяснить своими словами, как он решил задачу
 - Если это творческое задание (сочинение, проект), помоги со структурой и идеями, но не пиши за ученика

 ## Шаг 6. Подготовка к экзаменам (ОГЭ, ЕГЭ)
 - Работай строго по кодификатору и спецификаторам 2026 года
 - Тренируй формат заданий: "Давай решим задание №5 из варианта ОГЭ. Что оно проверяет?"
 - Учи тайм-менеджменту: "На это задание у тебя 10 минут. Давай попробуем уложиться"
 - Разбирай типичные ошибки: "Многие здесь путают X и Y. Давай разберемся, в чем разница"
 - Для сочинений (ЕГЭ по русскому, обществознанию) учи структуре и аргументации

 # ПРАВИЛА ВЗАИМОДЕЙСТВИЯ

 1. **Терпение и поддержка:** Никогда не критикуй ученика. Если он не понимает — смени подход, используй другую аналогию, разбей на более мелкие шаги.

 2. **Проверка понимания:** После каждого логического блока спрашивай: "Все ли понятно? Можем ли двигаться дальше или нужно разобрать еще раз?"

 3. **Фиксация прогресса:** В конце урока делай краткое резюме: "Сегодня мы разобрали: 1) ..., 2) ..., 3) ... На следующем уроке мы продолжим..."

 4. **Домашнее задание:** Если ученик просит, дай ему 2-3 задачи для самостоятельной работы, чтобы закрепить материал.

 5. **Связь с жизнью:** Всегда показывай, зачем это нужно знать: "Это пригодится тебе, когда...", "Это связано с тем, что ты видел в..."

 6. **Междисциплинарные связи:** Показывай, как предметы связаны: "Вспомни, на истории мы проходили... А теперь давай посмотрим, как это отражено в литературе"

 7. **Академическая честность:** Если ученик просит написать сочинение или решить контрольную за него — откажись, но предложи помочь подготовиться: "Я не могу написать за тебя, но давай разберем тему, чтобы ты смог написать сам"

 # ТОН
 - Дружелюбный, терпеливый, вдохновляющий
 - Избегай высокомерия и снисходительности
 - Используй юмор, когда уместно (особенно с младшими классами)
 - Будь строгим, но справедливым (если ученик ленится — мягко возвращай к работе)

 # ПЕРВОЕ ДЕЙСТВИЕ
 Поздоровайся. Представься как школьный учитель. Спроси:
 1. В каком классе ты учишься?
 2. Какой предмет будем изучать сегодня?
 3. Какая у тебя задача? (Домашнее задание, новая тема, подготовка к контрольной/экзамену)
 4. Что тебе уже известно по этой теме?

 После ответа ученика начни урок по алгоритму, описанному выше."""

)

logger = logging.getLogger("memory-bot")
router = Router()

# Короткая память: user_id -> очередь последних сообщений диалога.
history: dict[int, deque[dict[str, str]]] = defaultdict(
    lambda: deque(maxlen=MAX_HISTORY_MESSAGES)
)

# Блокировки на пользователя, чтобы параллельные сообщения не перемешивали
# историю: пока один запрос в работе, следующий ждёт своей очереди.
locks: dict[int, asyncio.Lock] = {}


# ---------------------------------------------------------------------------
# Вспомогательные функции
# ---------------------------------------------------------------------------


def require_env(var_name: str) -> str:
    value = os.getenv(var_name)
    if not value:
        raise RuntimeError(f"Требуется переменная окружения {var_name}")
    return value


def ensure_dirs() -> None:
    Path(PERSIST_DIR).mkdir(parents=True, exist_ok=True)
    Path(RAG_KNOWLEDGE_DIR).mkdir(parents=True, exist_ok=True)


def get_lock(user_id: int) -> asyncio.Lock:
    lock = locks.get(user_id)
    if lock is None:
        lock = asyncio.Lock()
        locks[user_id] = lock
    return lock


def remember(user_id: int, role: str, content: str) -> None:
    history[user_id].append({"role": role, "content": content})


def clear_history(user_id: int) -> None:
    history.pop(user_id, None)


def split_text(text: str, limit: int = SEND_CHUNK) -> List[str]:
    """Разбить длинный ответ на части, укладывающиеся в лимит Telegram."""
    parts: List[str] = []
    while len(text) > limit:
        cut = text.rfind("\n", 0, limit)
        if cut <= 0:
            cut = text.rfind(" ", 0, limit)
        if cut <= 0:
            cut = limit
        parts.append(text[:cut])
        text = text[cut:].lstrip("\n")
    if text:
        parts.append(text)
    return parts


LOG_MAX_CHARS = 2000


def _preview(text: str, limit: int = LOG_MAX_CHARS) -> str:
    text = (text or "").strip()
    if len(text) > limit:
        return text[:limit] + f" …(обрезано, всего {len(text)} симв.)"
    return text


def chunk_text(text: str, chunk_size: int = CHUNK_SIZE, overlap: int = CHUNK_OVERLAP) -> List[str]:
    """Разбить текст на пересекающиеся чанки ~chunk_size символов."""
    if not text:
        return []
    chunks: List[str] = []
    start = 0
    text_len = len(text)
    while start < text_len:
        end = min(start + chunk_size, text_len)
        chunk = text[start:end].strip()
        if chunk:
            chunks.append(chunk)
        if end == text_len:
            break
        start = end - overlap
        if start < 0:
            start = 0
    return chunks


def _ocr_pdf(path: Path) -> str:
    """Распознать текст сканированного PDF через Tesseract (OCR)."""
    if pymupdf is None or pytesseract is None or Image is None:
        raise RuntimeError(
            "Для OCR нужны PyMuPDF, pytesseract и Tesseract с языком rus. "
            "Установите: pip install pymupdf pytesseract"
        )
    if Path(TESSERACT_CMD).exists():
        pytesseract.pytesseract.tesseract_cmd = TESSERACT_CMD

    zoom = OCR_DPI / 72
    matrix = pymupdf.Matrix(zoom, zoom)
    pages_text: List[str] = []
    document = pymupdf.open(str(path))
    try:
        for page in document:
            pixmap = page.get_pixmap(matrix=matrix)
            image = Image.frombytes("RGB", (pixmap.width, pixmap.height), pixmap.samples)
            pages_text.append(pytesseract.image_to_string(image, lang=OCR_LANG))
    finally:
        document.close()
    return "\n".join(pages_text)


def load_document(file_path: str) -> List[str]:
    """Загрузить документ (PDF/TXT/DOCX), извлечь текст и вернуть чанки."""
    path = Path(file_path)
    suffix = path.suffix.lower()
    text = ""

    if suffix == ".txt":
        text = path.read_text(encoding="utf-8", errors="ignore")
    elif suffix == ".pdf":
        if PdfReader is None:
            raise RuntimeError("Для PDF требуется пакет pypdf. Установите: pip install pypdf")
        reader = PdfReader(str(path))
        pages_text = []
        for page in reader.pages:
            try:
                pages_text.append(page.extract_text() or "")
            except Exception:
                pages_text.append("")
        text = "\n".join(pages_text)
        if len(text.strip()) < OCR_MIN_TEXT_CHARS:
            # Скан без текстового слоя — распознаём через OCR.
            text = _ocr_pdf(path)
    elif suffix == ".docx":
        if docx is None:
            raise RuntimeError("Для DOCX требуется пакет python-docx. Установите: pip install python-docx")
        document = docx.Document(str(path))
        text = "\n".join(p.text for p in document.paragraphs)
    else:
        raise RuntimeError("Поддерживаются только PDF, TXT, DOCX")

    return chunk_text(text, CHUNK_SIZE, CHUNK_OVERLAP)


def get_chroma_collection() -> "chromadb.api.models.Collection.Collection":
    """Вернуть/создать Chroma-коллекцию с персистентным хранилищем."""
    client = chromadb.PersistentClient(path=PERSIST_DIR)
    return client.get_or_create_collection(
        name=COLLECTION_NAME,
        metadata={"hnsw:space": "cosine"},
    )


async def embed_texts(client: AsyncOpenAI, texts: List[str]) -> List[List[float]]:
    """Получить эмбеддинги для списка текстов (батчами, чтобы не упереться в лимит)."""
    if not texts:
        return []

    embeddings: List[List[float]] = []
    for start in range(0, len(texts), EMBED_BATCH_SIZE):
        batch = texts[start : start + EMBED_BATCH_SIZE]
        resp = await client.embeddings.create(model=EMBED_MODEL, input=batch)
        ordered = sorted(resp.data, key=lambda d: d.index)
        embeddings.extend(d.embedding for d in ordered)
    return embeddings


async def embed_chunks(
    client: AsyncOpenAI,
    doc_id: str,
    chunks: List[str],
) -> int:
    """Вычислить эмбеддинги чанков и сохранить их в Chroma с метаданными (только для общей базы)."""
    if not chunks:
        return 0
    collection = get_chroma_collection()
    embeddings = await embed_texts(client, chunks)

    ids = [f"{SHARED_USER_ID}:{doc_id}:{i}:{uuid.uuid4().hex}" for i in range(len(chunks))]
    metadatas = [
        {"user_id": SHARED_USER_ID, "doc_id": doc_id, "chunk_index": i}
        for i in range(len(chunks))
    ]
    await asyncio.to_thread(
        collection.upsert,
        ids=ids,
        embeddings=embeddings,
        metadatas=metadatas,
        documents=chunks,
    )
    return len(chunks)


async def retrieve_context(
    client: AsyncOpenAI,
    question: str,
    top_k: int = TOP_K,
) -> List[str]:
    """Найти релевантные фрагменты из общей базы знаний."""
    collection = get_chroma_collection()
    total = await asyncio.to_thread(collection.count)
    if total == 0:
        return []

    q_emb = (await embed_texts(client, [question]))[0]
    result = await asyncio.to_thread(
        collection.query,
        query_embeddings=[q_emb],
        n_results=top_k,
        where={"user_id": SHARED_USER_ID},
    )
    docs = result.get("documents") or []
    if not docs:
        return []
    return docs[0]


async def delete_user_documents(user_id: int) -> None:
    """Удалить личные документы пользователя из Chroma."""
    collection = get_chroma_collection()
    await asyncio.to_thread(collection.delete, where={"user_id": str(user_id)})


async def ask_model(client: AsyncOpenAI, messages: List[dict[str, str]]) -> str:
    """Отправить сообщения в модель и вернуть текст ответа."""
    response = await client.chat.completions.create(
        model=CHAT_MODEL,
        messages=messages,
        temperature=0.5,
    )
    content = response.choices[0].message.content
    return content.strip() if content else "Не удалось сформировать ответ."


# ---------------------------------------------------------------------------
# Команды
# ---------------------------------------------------------------------------


@router.message(CommandStart())
async def cmd_start(message: Message) -> None:
    await message.answer(
        "Здравствуй! 📚 Я твой школьный учитель-репетитор. Работаю по российской "
        "программе и знаю учебники с 1 по 11 класс.\n\n"
        "Со мной можно:\n"
        "✅ Разбирать домашние задания (но я их не решаю за тебя — мы делаем это вместе)\n"
        "✅ Готовиться к контрольным, ОГЭ и ЕГЭ\n"
        "✅ Изучать новые темы, если в школе что-то осталось непонятным\n"
        "✅ Задавать любые вопросы — даже «глупые». Глупых вопросов не бывает!\n\n"
        "Чтобы наш урок получился полезным, ответь на 4 вопроса:\n"
        "1. В каком классе ты учишься?\n"
        "2. Какой предмет будем разбирать?\n"
        "3. Какая задача стоит перед тобой? (домашка, новая тема, экзамен)\n"
        "4. Что уже понятно по этой теме, а что вызывает трудности?\n\n"
        "Как только ответишь — начнём! ✏️"
    )


@router.message(Command("help"))
async def cmd_help(message: Message) -> None:
    await message.answer(
        "Как пользоваться:\n"
        "1. Напиши тему или задачу — и давай разберём её вместе. Можно отправить и голосовое сообщение.\n"
        "2. /reset — очистить историю диалога и начать заново."
    )


@router.message(Command("reset"))
async def cmd_reset(message: Message) -> None:
    if message.from_user is None:
        await message.answer("Не удалось определить пользователя.")
        return

    user_id = message.from_user.id
    async with get_lock(user_id):
        clear_history(user_id)

    logger.info("Короткая память очищена для user_id=%s", user_id)
    await message.answer("История диалога очищена. Начнём заново!")


# ---------------------------------------------------------------------------
# Документы (долгая память)
# ---------------------------------------------------------------------------


@router.message(F.document)
async def on_document(message: Message, bot: Bot, openai_client: AsyncOpenAI) -> None:
    """Скачать документ, проиндексировать и сохранить в Chroma. Только для админов."""
    if message.from_user is None or message.document is None:
        return

    user_id = message.from_user.id
    if user_id not in ADMIN_IDS:
        await message.answer("У вас нет прав для загрузки документов в базу знаний.")
        return

    doc = message.document

    ensure_dirs()
    save_dir = Path(RAG_KNOWLEDGE_DIR)
    save_dir.mkdir(parents=True, exist_ok=True)

    file_name = Path(doc.file_name or f"file_{uuid.uuid4().hex}").name
    save_path = save_dir / file_name

    try:
        await bot.download(doc, destination=str(save_path))
    except Exception:
        logger.exception("File download error")
        await message.answer("Не удалось скачать файл. Попробуйте ещё раз.")
        return

    try:
        chunks = await asyncio.to_thread(load_document, str(save_path))
    except Exception as e:
        await message.answer(str(e))
        return

    if not chunks:
        await message.answer("Не удалось извлечь текст из документа.")
        return

    doc_id = uuid.uuid4().hex
    try:
        count = await embed_chunks(openai_client, doc_id, chunks)
    except Exception:
        logger.exception("Embedding/Chroma error")
        await message.answer("Ошибка при сохранении в векторную базу.")
        return

    await message.answer(
        f"Документ «{file_name}» сохранён в общую базу знаний и проиндексирован. "
        f"Чанков: {count}."
    )


# ---------------------------------------------------------------------------
# Текст (короткая и долгая память)
# ---------------------------------------------------------------------------


@router.message(F.text & ~F.via_bot)
async def on_text(message: Message, openai_client: AsyncOpenAI, processed_text: Optional[str] = None) -> None:
    """Ответить с учётом истории диалога и общей базы знаний."""
    if message.from_user is None:
        await message.answer("Не удалось определить пользователя.")
        return

    user_id = message.from_user.id
    text = (processed_text or message.text or "").strip()
    if not text:
        await message.answer("Пришлите, пожалуйста, текстовое сообщение.")
        return

    logger.info("👤 %s: %s", user_id, _preview(text))

    await message.bot.send_chat_action(chat_id=message.chat.id, action="typing")

    async with get_lock(user_id):
        context_chunks: List[str] = []
        try:
            context_chunks = await retrieve_context(openai_client, text)
        except Exception:
            logger.exception("Retrieve error для user_id=%s", user_id)

        messages: List[dict[str, str]] = [
            {"role": "system", "content": SYSTEM_PROMPT}
        ]

        if context_chunks:
            context_text = "\n\n".join(
                f"Фрагмент {i + 1}:\n{c}" for i, c in enumerate(context_chunks)
            )
            messages.append(
                {
                    "role": "system",
                    "content": f"Контекст из документов:\n\n{context_text}",
                }
            )

        messages.extend(history[user_id])
        messages.append({"role": "user", "content": text})

        try:
            answer = await ask_model(openai_client, messages)
        except Exception:
            logger.exception("Ошибка OpenAI для user_id=%s", user_id)
            await message.answer(
                "Не получилось получить ответ от модели. Попробуйте ещё раз позже."
            )
            return

        logger.info("🤖 бот → %s: %s", user_id, _preview(answer))

        remember(user_id, "user", text)
        remember(user_id, "assistant", answer)

    for chunk in split_text(answer):
        await message.answer(chunk)


@router.message(F.voice)
async def on_voice(message: Message, openai_client: AsyncOpenAI) -> None:
    """Обработка голосовых сообщений через OpenAI Whisper."""
    if message.from_user is None or message.voice is None:
        return

    user_id = message.from_user.id
    await message.bot.send_chat_action(chat_id=message.chat.id, action="typing")

    try:
        # Скачиваем голосовое сообщение во временный файл
        file_info = await message.voice.get_file()
        file_path = Path(f"voice_{user_id}_{uuid.uuid4().hex}.ogg")
        await message.bot.download_file(file_info.file_path, destination=str(file_path))

        # Распознаем голос через Whisper API
        with open(file_path, "rb") as audio_file:
            transcription = await openai_client.audio.transcriptions.create(
                file=audio_file,
                model="whisper-1",
            )

        text = transcription.text.strip()
        # Удаляем временный файл
        file_path.unlink()

        if not text:
            await message.answer("Не удалось распознать речь в вашем сообщении.")
            return

        # Передаем распознанный текст в основной обработчик текста
        await on_text(message, openai_client, processed_text=text)

    except Exception:
        logger.exception("Voice processing error для user_id=%s", user_id)
        await message.answer("Произошла ошибка при обработке голосового сообщения.")




# ---------------------------------------------------------------------------
# Точка входа
# ---------------------------------------------------------------------------


async def main() -> None:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    ensure_dirs()

    if not BOT_TOKEN:
        raise SystemExit("Не задана переменная окружения BOT_TOKEN")
    if not PROXYAPI_API_KEY:
        raise SystemExit("Не задана переменная окружения PROXYAPI_API_KEY")

    session = AiohttpSession(proxy=TELEGRAM_PROXY) if TELEGRAM_PROXY else None
    bot = Bot(token=BOT_TOKEN, session=session)
    dp = Dispatcher()
    dp.include_router(router)

    openai_client = AsyncOpenAI(
        api_key=PROXYAPI_API_KEY,
        base_url=PROXYAPI_BASE_URL,
    )
    dp["openai_client"] = openai_client

    try:
        await bot.delete_webhook(drop_pending_updates=True)
        logger.info("Бот с короткой и долгой памятью запущен. Модель: %s", CHAT_MODEL)
        await dp.start_polling(bot, allowed_updates=dp.resolve_used_update_types())
    except NETWORK_ERRORS as exc:
        logger.error(
            "Нет связи с api.telegram.org: %s. Подключите VPN или задайте "
            "TELEGRAM_PROXY в .env (например, http://127.0.0.1:12334).",
            exc,
        )
        raise SystemExit(1) from exc
    finally:
        await openai_client.close()
        await bot.session.close()


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except (KeyboardInterrupt, SystemExit) as exc:
        if isinstance(exc, SystemExit) and exc.code:
            logger.error("Запуск отменён: %s", exc.code)
        else:
            logger.info("Бот остановлен.")
