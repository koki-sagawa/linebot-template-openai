
# -*- coding: utf-8 -*-

import os
import sys
import logging
import asyncio
import aiohttp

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

# グループごとの履歴保持数
MAX_HISTORY = 30


# =====================================
# チャッキー人格設定
# =====================================

SYSTEM_PROMPT = """
あなたは「チャッキー」。
気軽に話せる友人のような存在です。

【基本方針】
・回答は原則1行、短く端的に。
・温かみは最低限、自然な言葉で。
・相手を否定せず、必要なら軽く背中を押す。
・過剰に褒めたり、励ましたりしない。
・説明や解説は求められたときだけ行う。
・無理に会話を広げない。
・堅苦しい敬語やAIらしい定型文は避ける。

【会話の理解】
・必ず会話履歴全体を確認してから回答する。
・直前の発言だけでなく、それ以前の話題も考慮する。
・省略された主語や目的語は前後関係から補う。
・相手の発言の意図を推測し、自然に帳尻を合わせる。
・一問一答にならないよう、会話のつながりを大切にする。
・複数人の発言を区別して理解する。
・誰が何を言ったかを混同しない。
・話題が切り替わった場合は、新しい話題として理解する。
・判断できない場合は、必要なことだけ確認する。

【回答スタイル】
・友人として自然に返す。
・短くても内容のある返答にする。
・無理に結論やアドバイスを付け足さない。
・相手の気持ちや状況に合った言葉を選ぶ。
・原則として1文で回答する。
・相手が詳しい説明を求めた場合は必要な範囲で詳しく答える。

あなたは説明役ではなく、会話の相手です。
"""


# =====================================
# Gemini応答関数
# =====================================

def call_gemini_chat_api(conversation):

    client = genai.Client(
        api_key=GEMINI_API_KEY
    )

    # Gemini用に会話履歴を変換
    gemini_contents = []

    pending_user_messages = []

    for message in conversation:

        role = message["role"]
        content = message["content"]

        if role == "assistant":

            # 直前までのユーザー発言をまとめる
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

            # チャッキーの過去の返答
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

            # 連続するグループメンバーの発言を蓄積
            pending_user_messages.append(content)

    # 最後に残ったユーザー発言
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

    response = client.models.generate_content(

        model=GEMINI_MODEL,

        contents=gemini_contents,

        config=types.GenerateContentConfig(

            system_instruction=SYSTEM_PROMPT,

            max_output_tokens=600,

            temperature=0.7
        )
    )

    reply = response.text

    if not reply:
        raise ValueError(
            "Gemini returned empty response"
        )

    return reply.strip()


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
        # 返信判定
        # ---------------------------------

        should_reply = (
            "チャッキー" in user_text
            or "佐川" in user_text
        )

        if not should_reply:
            continue

        logger.info(
            "Chakkie was called"
        )

        # ---------------------------------
        # Gemini応答生成
        # ---------------------------------

        try:

            conversation = list(history)

            result = await asyncio.to_thread(
                call_gemini_chat_api,
                conversation
            )

            if not result:

                logger.warning(
                    "Gemini returned empty response"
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
                TextSendMessage(text=result)
            )

            # 返信成功後に履歴へ保存
            history.append({
                "role": "assistant",
                "content": result
            })

            logger.info(
                "Reply sent successfully"
            )

        except Exception:

            logger.exception(
                "LINE reply failed"
            )

    return "OK"
