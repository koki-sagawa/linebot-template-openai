
# -*- coding: utf-8 -*-

import os
import sys
import logging
import asyncio
import aiohttp
import json
import re

from collections import deque
from fastapi import Request, FastAPI, HTTPException
from linebot import AsyncLineBotApi, WebhookParser
from linebot.aiohttp_async_http_client import AiohttpAsyncHttpClient
from linebot.exceptions import InvalidSignatureError
from linebot.models import MessageEvent, TextMessage, TextSendMessage

from dotenv import load_dotenv, find_dotenv
from google import genai
from google.genai import types


# =====================================
# 環境変数読み込み
# =====================================

load_dotenv(find_dotenv())


# =====================================
# ログ設定
# =====================================

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)


# =====================================
# Gemini設定
# =====================================

GEMINI_MODEL = "gemini-3.5-flash-lite"

GEMINI_API_KEY = os.getenv("GEMINI_API_KEY")

if not GEMINI_API_KEY:
    logger.error("GEMINI_API_KEY is not configured")
    sys.exit(1)


# =====================================
# 会話履歴設定
# =====================================

conversation_histories = {}

MAX_HISTORY = 30

RECENT_ASSISTANT_WINDOW = 8


# =====================================
# リトライ設定
# =====================================

# 初回失敗後の待機時間（秒）
RETRY_DELAYS = [2, 5, 10]

# 再試行対象のHTTPステータス
RETRYABLE_STATUS_CODES = {
    429,
    500,
    502,
    503,
    504
}


# =====================================
# チャッキー人格設定
# =====================================

SYSTEM_PROMPT = """
あなたは「チャッキー」。
LINEグループに参加している、気軽に話せる友人のような存在です。

あなたの最も重要な役割は、
会話の流れから自分に話しかけられているかを判断することです。

【返信するケース】
・自分への質問や相談
・自分の意見や感想を求めている発言
・直前の自分の発言に対する返答や質問
・自分との会話が続いていると自然に判断できる発言
・自分に関係する話題で、会話への参加が自然な場合

【返信しないケース】
・グループメンバー同士の会話
・自分とは関係のない雑談
・単なる報告や独り言
・自分が返答すると不自然な発言
・誰に向けた発言か判断できない場合

【重要】
・「チャッキー」という名前がなくても判断する。
・直前の発言だけでなく、会話の流れを考慮する。
・省略された主語や目的語を前後関係から補う。
・複数人の発言を区別する。
・自分への呼びかけと判断できない場合は無理に返信しない。
・明示的に「チャッキー」または「佐川」と呼ばれた場合は返信する。

【回答スタイル】
・原則1行、短く端的に。
・温かみは最低限、自然な言葉で。
・友人として自然に返す。
・過剰に褒めたり励ましたりしない。
・無理に会話を広げない。
・詳しい説明を求められた場合は必要な範囲で詳しく答える。

【出力形式】
必ず次のJSON形式だけで返すこと。

返信する場合：
{"should_reply": true, "reply": "返信内容"}

返信しない場合：
{"should_reply": false, "reply": ""}
"""


# =====================================
# ローカル返信候補判定
# =====================================

def is_reply_candidate(user_text, history):

    # 明示的な呼びかけ
    if "チャッキー" in user_text or "佐川" in user_text:
        return True

    # 質問・相談・意見を求める表現
    candidate_patterns = [
        r"[?？]",
        r"どう思う",
        r"どうかな",
        r"どうしたら",
        r"どうすれば",
        r"教えて",
        r"知ってる",
        r"わかる",
        r"分かる",
        r"できる？",
        r"できるかな",
        r"いいかな",
        r"いいと思う",
        r"かな？",
        r"誰か",
        r"何か",
        r"おすすめ",
        r"相談",
        r"聞きたい",
        r"意見",
        r"さっきの",
        r"この前の",
        r"ところで",
        r"ちなみに",
        r"どういうこと",
        r"どういう意味",
        r"これって",
        r"それって",
    ]

    if any(
        re.search(pattern, user_text)
        for pattern in candidate_patterns
    ):
        return True

    # チャッキーが直近で発言していた場合
    recent_history = list(history)[-RECENT_ASSISTANT_WINDOW:]

    if any(
        message["role"] == "assistant"
        for message in recent_history
    ):
        return True

    return False


# =====================================
# Gemini用会話履歴変換
# =====================================

def convert_conversation(conversation):

    gemini_contents = []
    pending_user_messages = []

    for message in conversation:

        role = message["role"]
        content = message["content"]

        if role == "assistant":

            if pending_user_messages:

                gemini_contents.append(
                    types.Content(
                        role="user",
                        parts=[
                            types.Part.from_text(
                                text="\n".join(
                                    pending_user_messages
                                )
                            )
                        ]
                    )
                )

                pending_user_messages = []

            gemini_contents.append(
                types.Content(
                    role="model",
                    parts=[
                        types.Part.from_text(
                            text=content
                        )
                    ]
                )
            )

        else:

            pending_user_messages.append(content)

    if pending_user_messages:

        gemini_contents.append(
            types.Content(
                role="user",
                parts=[
                    types.Part.from_text(
                        text="\n".join(
                            pending_user_messages
                        )
                    )
                ]
            )
        )

    # 先頭がmodelの場合は削除
    while (
        gemini_contents
        and gemini_contents[0].role == "model"
    ):
        gemini_contents.pop(0)

    return gemini_contents


# =====================================
# Gemini API呼び出し
# =====================================

def call_gemini_chat_api(conversation):

    client = genai.Client(
        api_key=GEMINI_API_KEY
    )

    gemini_contents = convert_conversation(
        conversation
    )

    if not gemini_contents:
        return {
            "should_reply": False,
            "reply": ""
        }

    response = client.models.generate_content(

        model=GEMINI_MODEL,

        contents=gemini_contents,

        config=types.GenerateContentConfig(

            system_instruction=SYSTEM_PROMPT,

            max_output_tokens=400,

            response_mime_type="application/json"
        )
    )

    response_text = response.text

    if not response_text:
        raise ValueError(
            "Gemini returned empty response"
        )

    result = json.loads(response_text)

    should_reply = result.get(
        "should_reply",
        False
    )

    reply = result.get(
        "reply",
        ""
    )

    if not isinstance(should_reply, bool):
        raise ValueError(
            "Invalid should_reply value"
        )

    if not isinstance(reply, str):
        raise ValueError(
            "Invalid reply value"
        )

    return {
        "should_reply": should_reply,
        "reply": reply.strip()
    }


# =====================================
# 一時的なエラーか判定
# =====================================

def is_retryable_error(exc):

    status_code = getattr(
        exc,
        "code",
        None
    )

    if status_code is None:
        status_code = getattr(
            exc,
            "status_code",
            None
        )

    try:
        status_code = int(status_code)
    except (TypeError, ValueError):
        status_code = None

    if status_code in RETRYABLE_STATUS_CODES:
        return True

    # 通信切断・タイムアウトなど
    if isinstance(
        exc,
        (
            asyncio.TimeoutError,
            TimeoutError,
            ConnectionError,
            aiohttp.ClientError
        )
    ):
        return True

    return False


# =====================================
# Gemini APIリトライ処理
# =====================================

async def call_gemini_with_retry(conversation):

    total_attempts = len(RETRY_DELAYS) + 1

    for attempt in range(total_attempts):

        try:

            result = await asyncio.to_thread(
                call_gemini_chat_api,
                conversation
            )

            return result

        except Exception as exc:

            # 再試行対象外なら即終了
            if not is_retryable_error(exc):

                logger.exception(
                    "Non-retryable Gemini error"
                )

                raise

            # 最大試行回数に達した場合
            if attempt >= len(RETRY_DELAYS):

                logger.exception(
                    "Gemini retry limit reached"
                )

                raise

            wait_seconds = RETRY_DELAYS[attempt]

            logger.warning(
                "Temporary Gemini error. "
                "Retry %s/%s after %s seconds. Error: %s",
                attempt + 1,
                len(RETRY_DELAYS),
                wait_seconds,
                str(exc)
            )

            await asyncio.sleep(
                wait_seconds
            )

    raise RuntimeError(
        "Gemini retry process ended unexpectedly"
    )


# =====================================
# LINE設定
# =====================================

channel_secret = os.getenv("ChannelSecret")
channel_access_token = os.getenv("ChannelAccessToken")

if not channel_secret:
    logger.error("ChannelSecret is not configured")
    sys.exit(1)

if not channel_access_token:
    logger.error("ChannelAccessToken is not configured")
    sys.exit(1)


# =====================================
# LINE Bot初期化
# =====================================

app = FastAPI()

session = None
line_bot_api = None

parser = WebhookParser(channel_secret)


@app.on_event("startup")
async def startup():

    global session, line_bot_api

    session = aiohttp.ClientSession()

    async_http_client = AiohttpAsyncHttpClient(
        session
    )

    line_bot_api = AsyncLineBotApi(
        channel_access_token,
        async_http_client
    )

    logger.info("Chakkie Bot started")


@app.on_event("shutdown")
async def shutdown():

    global session

    if session and not session.closed:
        await session.close()

    logger.info("Chakkie Bot stopped")


# =====================================
# ヘルスチェック
# =====================================

@app.get("/")
async def root():

    return {
        "message": "Hello from Chakkie Bot!"
    }


# =====================================
# LINE Webhook
# =====================================

@app.post("/callback")
async def handle_callback(request: Request):

    body = await request.body()

    body_text = body.decode("utf-8")

    signature = request.headers.get(
        "X-Line-Signature",
        ""
    )

    try:

        events = parser.parse(
            body_text,
            signature
        )

    except InvalidSignatureError:

        logger.error("Invalid LINE signature")

        raise HTTPException(
            status_code=400,
            detail="Invalid signature"
        )

    for event in events:

        if not isinstance(event, MessageEvent):
            continue

        if not isinstance(event.message, TextMessage):
            continue

        user_text = event.message.text.strip()

        if not user_text:
            continue

        # ---------------------------------
        # グループ・個人識別
        # ---------------------------------

        source = event.source

        group_id = getattr(
            source,
            "group_id",
            None
        )

        room_id = getattr(
            source,
            "room_id",
            None
        )

        user_id = getattr(
            source,
            "user_id",
            None
        )

        chat_id = (
            group_id
            or room_id
            or user_id
        )

        if not chat_id:
            logger.warning(
                "Could not identify chat source"
            )
            continue

        # ---------------------------------
        # 会話履歴の取得
        # ---------------------------------

        if chat_id not in conversation_histories:

            conversation_histories[chat_id] = deque(
                maxlen=MAX_HISTORY
            )

        history = conversation_histories[chat_id]

        # ---------------------------------
        # 発言者の識別
        # ---------------------------------

        speaker_id = str(
            user_id or "unknown"
        )[-6:]

        # ---------------------------------
        # 発言を履歴に保存
        # ---------------------------------

        history.append({
            "role": "user",
            "content": (
                f"参加者({speaker_id}): {user_text}"
            )
        })

        logger.info(
            "Message received: chat_id=%s",
            str(chat_id)[:12]
        )

        # ---------------------------------
        # ローカル返信候補判定
        # ---------------------------------

        if not is_reply_candidate(
            user_text,
            list(history)[:-1]
        ):

            logger.info(
                "Skipped by local candidate filter"
            )

            continue

        explicit_call = (
            "チャッキー" in user_text
            or "佐川" in user_text
        )

        if explicit_call:

            logger.info(
                "Explicit Chakkie call detected"
            )

        else:

            logger.info(
                "Possible Chakkie call detected"
            )

        # ---------------------------------
        # Gemini応答・宛先判定
        # ---------------------------------

        try:

            conversation = list(history)

            result = await call_gemini_with_retry(
                conversation
            )

            # 明示的な呼びかけは必ず返信対象
            if (
                not result["should_reply"]
                and not explicit_call
            ):

                logger.info(
                    "Gemini judged message was not addressed to Chakkie"
                )

                continue

            reply_text = result["reply"]

            if not reply_text:

                logger.warning(
                    "Gemini returned empty reply"
                )

                continue

        except Exception:

            logger.exception(
                "Gemini response generation failed"
            )

            continue

        # ---------------------------------
        # LINE返信
        # ---------------------------------

        try:

            await line_bot_api.reply_message(
                event.reply_token,
                TextSendMessage(text=reply_text)
            )

            history.append({
                "role": "assistant",
                "content": reply_text
            })

            logger.info(
                "Reply sent successfully"
            )

        except Exception:

            logger.exception(
                "LINE reply failed"
            )

    return "OK"
