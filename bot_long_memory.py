import asyncio
import os
import logging
import uuid
from pathlib import Path
from typing import List, Dict, Optional, Tuple

from aiogram import Bot, Dispatcher, Router, F
from aiogram.types import Message, Document
from aiogram.filters import CommandStart
from aiogram.enums.parse_mode import ParseMode

from openai import OpenAI
from dotenv import load_dotenv
import chromadb

load_dotenv()

os.environ["NO_PROXY"] = "*"
os.environ["no_proxy"] = "*"

# Опциональные зависимости для парсинга документов
try:
    from pypdf import PdfReader  # type: ignore
except Exception:
    PdfReader = None  # будет обработано в runtime

try:
    import docx  # python-docx
except Exception:
    docx = None  # будет обработано в runtime


# -----------------------------
# Константы и настройки
# -----------------------------
PERSIST_DIR = "./memory"  # папка для ChromaDB
UPLOADS_DIR = "./uploads"  # папка для загруженных файлов
CHUNK_SIZE = 500
CHUNK_OVERLAP = 50
SHARED_USER_ID = "shared"  # документы, доступные всем пользователям


router = Router()


def require_env(var_name: str) -> str:
    value = os.getenv(var_name)
    if not value:
        raise RuntimeError(f"Требуется переменная окружения {var_name}")
    return value


def ensure_dirs() -> None:
    Path(PERSIST_DIR).mkdir(parents=True, exist_ok=True)
    Path(UPLOADS_DIR).mkdir(parents=True, exist_ok=True)


def chunk_text(text: str, chunk_size: int = CHUNK_SIZE, overlap: int = CHUNK_OVERLAP) -> List[str]:
    """Разбиваем текст на пересекающиеся чанки ~chunk_size символов."""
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


def load_document(file_path: str) -> List[str]:
    """Загружает документ (PDF/TXT/DOCX), извлекает текст и возвращает чанки."""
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
    elif suffix in (".docx", ".doc"):
        if docx is None:
            raise RuntimeError("Для DOCX требуется пакет python-docx. Установите: pip install python-docx")
        document = docx.Document(str(path))
        text = "\n".join(p.text for p in document.paragraphs)
    else:
        raise RuntimeError("Поддерживаются только PDF, TXT, DOCX")

    return chunk_text(text, CHUNK_SIZE, CHUNK_OVERLAP)


def get_chroma_collection() -> "chromadb.api.models.Collection.Collection":
    """Возвращает/создаёт Chroma коллекцию с персистентным хранилищем."""
    client = chromadb.PersistentClient(path=PERSIST_DIR)
    collection = client.get_or_create_collection(name="long_memory", metadata={"hnsw:space": "cosine"})
    return collection


def embed_texts(client: OpenAI, texts: List[str]) -> List[List[float]]:
    """Получаем эмбеддинги для списка текстов с помощью OpenAI Embeddings API."""
    if not texts:
        return []
    resp = client.embeddings.create(model=os.getenv("EMBED_MODEL", "text-embedding-3-small"), input=texts)
    # Порядок соответствует входу
    return [d.embedding for d in resp.data]


def embed_chunks(client: OpenAI, user_id: object, doc_id: str, chunks: List[str]) -> int:
    """Вычисляет эмбеддинги чанков и сохраняет их в Chroma с метаданными."""
    if not chunks:
        return 0
    collection = get_chroma_collection()
    embeddings = embed_texts(client, chunks)

    ids = [f"{user_id}:{doc_id}:{i}:{uuid.uuid4().hex}" for i in range(len(chunks))]
    metadatas = [{"user_id": str(user_id), "doc_id": doc_id, "chunk_index": i} for i in range(len(chunks))]
    collection.upsert(ids=ids, embeddings=embeddings, metadatas=metadatas, documents=chunks)
    return len(chunks)


def retrieve_context(client: OpenAI, user_id: int, question: str, top_k: int = 5, doc_id: Optional[str] = None) -> List[str]:
    """Находит релевантные фрагменты из Chroma по вопросу пользователя."""
    collection = get_chroma_collection()
    q_emb = embed_texts(client, [question])[0]

    owner_filter: Dict[str, object] = {
        "$or": [{"user_id": str(user_id)}, {"user_id": SHARED_USER_ID}]
    }
    where: Dict[str, object] = owner_filter
    if doc_id:
        where = {"$and": [{"doc_id": doc_id}, owner_filter]}

    result = collection.query(query_embeddings=[q_emb], n_results=top_k, where=where)
    docs = result.get("documents") or []
    if not docs:
        return []
    # docs — список списков; берём первую выдачу
    return docs[0]


async def answer_question(client: OpenAI, context_chunks: List[str], question: str) -> str:
    """Формирует ответ через OpenAI Chat Completions, строго опираясь на контекст."""
    system_prompt = (
        "# РОЛЬ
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

### Математика (Алгебра, Геометрия):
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

После ответа ученика начни урок по алгоритму, описанному выше."
    )

    context_text = "\n\n".join(f"Фрагмент {i+1}:\n{c}" for i, c in enumerate(context_chunks)) or ""

    messages = [
        {"role": "system", "content": system_prompt},
        {"role": "user", "content": f"Контекст:\n{context_text}\n\nВопрос: {question}"},
    ]

    completion = await asyncio.to_thread(
        client.chat.completions.create,
        model=os.getenv("CHAT_MODEL", "gpt-4o-mini"),
        messages=messages,
        temperature=0.2,
        max_tokens=600,
    )
    return completion.choices[0].message.content or ""


@router.message(CommandStart())
async def on_start(message: Message) -> None:
    await message.answer(
        "Привет! Загрузите PDF/TXT/DOCX — я сохраню его в векторной базе.\n"
        "После загрузки задайте вопрос по документу."
    )


@router.message(F.document)
async def on_document(message: Message, bot: Bot) -> None:
    """Обработка загрузки файла: сохраняем, индексируем, заносим в Chroma."""
    user_id = message.from_user.id if message.from_user else 0
    doc: Document = message.document

    try:
        openai_api_key = require_env("PROXYAPI_API_KEY")
    except RuntimeError as e:
        await message.answer(str(e))
        return

    client = OpenAI(api_key=openai_api_key, base_url=os.getenv("PROXYAPI_BASE_URL") or None)

    # Скачиваем файл во временную папку пользователя
    ensure_dirs()
    user_dir = Path(UPLOADS_DIR) / str(user_id)
    user_dir.mkdir(parents=True, exist_ok=True)

    file_name = doc.file_name or f"file_{uuid.uuid4().hex}"
    save_path = user_dir / file_name

    try:
        file_info = await bot.get_file(doc.file_id)
        file_url = f"https://api.telegram.org/file/bot{bot.token}/{file_info.file_path}"
        # aiogram не предоставляет прямой скачки по URL в 3.x, используем HTTP
        import aiohttp
        async with aiohttp.ClientSession() as session:
            async with session.get(file_url) as resp:
                resp.raise_for_status()
                data = await resp.read()
        save_path.write_bytes(data)
    except Exception as e:
        logging.exception("File download error")
        await message.answer("Не удалось скачать файл. Попробуйте ещё раз.")
        return

    # Загружаем и чанкуем документ
    try:
        chunks = load_document(str(save_path))
    except Exception as e:
        await message.answer(str(e))
        return

    if not chunks:
        await message.answer("Не удалось извлечь текст из документа.")
        return

    # Вставляем эмбеддинги в Chroma
    doc_id = uuid.uuid4().hex
    try:
        count = embed_chunks(client, user_id, doc_id, chunks)
    except Exception:
        logging.exception("Embedding/Chroma error")
        await message.answer("Ошибка при сохранении в векторную базу.")
        return

    await message.answer(f"Документ сохранён и проиндексирован. Чанков: {count}. Теперь задайте вопрос.")


@router.message(F.text & ~F.via_bot)
async def on_question(message: Message) -> None:
    """Ответы на вопросы на основе векторной БД (RAG)."""
    user_id = message.from_user.id if message.from_user else 0
    question = message.text or ""

    try:
        openai_api_key = require_env("PROXYAPI_API_KEY")
    except RuntimeError as e:
        await message.answer(str(e))
        return

    client = OpenAI(api_key=openai_api_key, base_url=os.getenv("PROXYAPI_BASE_URL") or None)

    try:
        context_chunks = retrieve_context(client, user_id, question, top_k=5)
    except Exception:
        logging.exception("Retrieve error")
        await message.answer("Ошибка поиска по базе. Попробуйте позже.")
        return

    if not context_chunks:
        await message.answer("Контекст не найден. Загрузите документ и попробуйте снова.")
        return

    try:
        reply = await answer_question(client, context_chunks, question)
    except Exception:
        logging.exception("OpenAI Chat error")
        await message.answer("Не удалось получить ответ от модели.")
        return

    await message.answer(reply)


async def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    ensure_dirs()

    bot_token = require_env("BOT_TOKEN")
    bot = Bot(token=bot_token, parse_mode=ParseMode.HTML)
    dp = Dispatcher()
    dp.include_router(router)

    logging.info("Бот (долгая память) запущен. Ожидаю сообщения...")
    await dp.start_polling(bot, allowed_updates=dp.resolve_used_update_types())


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except (KeyboardInterrupt, SystemExit):
        pass