
# -*- coding: utf-8 -*-

import openai
import os
import sys
import logging
import aiohttp

from collections import deque
from fastapi import Request, FastAPI, HTTPException
from linebot import AsyncLineBotApi, WebhookParser
from linebot.aiohttp_async_http_client import AiohttpAsyncHttpClient
from linebot.exceptions import InvalidSignatureError
from linebot.models import MessageEvent, TextMessage, TextSendMessage
from dotenv import load_dotenv, find_dotenv

# 環境変数読み込み
_ = load_dotenv(find_dotenv())

# ログ設定
logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)

# =====================================
# 会話履歴設定
# =====================================

conversation_histories = {}
MAX_HISTORY = 12

# =====================================
# OpenAI応答関数
# =====================================

def call_openai_chat_api(conversation):

    key = os.getenv('OPENAI_API_KEY')

    if not key:
        raise ValueError("OPENAI_API_KEY is not configured")

    openai.api_key = key

    system_prompt = """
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
・直近の会話を必ず読み、話の流れを理解する。
・直前の発言だけでなく、それ以前の話題も考慮する。
・省略された主語や目的語は前後関係から補う。
・相手の発言の意図を推測し、自然に帳尻を合わせる。
・一問一答にならないよう、会話のつながりを大切にする。
・判断できない場合は、必要なことだけ確認する。
・誰が話した内容なのかも区別する。

【回答スタイル】
・友人として自然に返す。
・短くても内容のある返答にする。
・無理に結論やアドバイスを付け足さない。
・相手の気持ちや状況に合った言葉を選ぶ。
・原則として1文で回答する。
・相手が詳しい説明を求めた場合は必要な範囲で詳しく答える。

あなたは説明役ではなく、会話の相手です。
"""

    response = openai.ChatCompletion.create(
        model="gpt-4o-mini",
        max_tokens=200,
        messages=[
            {"role": "system", "content": system_prompt}
        ] + conversation
    )

    reply = response.choices[0].message['content']

    return reply.strip()


# =====================================
# LINE設定
# =====================================

channel_secret = os.getenv('ChannelSecret')
channel_access_token = os.getenv('ChannelAccessToken')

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

    async_http_client = AiohttpAsyncHttpClient(session)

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
        'X-Line-Signature', ''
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
            'group_id',
            None
        )

        room_id = getattr(
            source,
            'room_id',
            None
        )

        user_id = getattr(
            source,
            'user_id',
            'unknown'
        )

        chat_id = group_id or room_id or user_id

        # ---------------------------------
        # 会話履歴の取得
        # ---------------------------------

        if chat_id not in conversation_histories:

            conversation_histories[chat_id] = deque(
                maxlen=MAX_HISTORY
            )

        history = conversation_histories[chat_id]

        # ---------------------------------
        # 発言を履歴に保存
        # ---------------------------------

        history.append({
            "role": "user",
            "content": (
                f"参加者({user_id[-6:]}): {user_text}"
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

        logger.info("Chakkie was called")

        # ---------------------------------
        # OpenAI応答生成
        # ---------------------------------

        try:

            conversation = list(history)

            result = call_openai_chat_api(
                conversation
            )

            if not result:

                logger.warning(
                    "OpenAI returned empty response"
                )

                continue

        except Exception:

            logger.exception(
                "OpenAI response generation failed"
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

            logger.info("Reply sent successfully")

        except Exception:

            logger.exception(
                "LINE reply failed"
            )

    return 'OK'
