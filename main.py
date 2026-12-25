# -*- coding: utf-8 -*-

import os
import sys
import logging
import asyncio
import aiohttp
import json
import re

from collections import deque
from datetime import datetime, timezone, timedelta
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
# タイムゾーン設定（日本時間）
# =====================================

JST = timezone(timedelta(hours=9))
WEEKDAYS_JA = ["月", "火", "水", "木", "金", "土", "日"]


# =====================================
# Gemini設定
# =====================================

GEMINI_MODEL = "gemini-3.5-flash-lite"

GEMINI_API_KEY = os.getenv("GEMINI_API_KEY")

if not GEMINI_API_KEY:
    logger.error("GEMINI_API_KEY is not configured")
    sys.exit(1)


# =====================================
# 会話履歴・重複防止・メモリ設定
# =====================================

conversation_histories = {}

MAX_HISTORY = 50

# チャッキーが直近に発言していた場合の判定範囲
RECENT_ASSISTANT_WINDOW = 8

# 重複Webhook防止（直近500件のメッセージIDを保持）
processed_message_ids = deque(maxlen=500)

# カスタム呼び名：キー (chat_id, user_id) -> "呼び名"
custom_nicknames = {}

# ユーザーごとの記憶メモ：キー (chat_id, user_id) -> deque(["メモ1", ...])
user_memories = {}
MAX_MEMORIES_PER_USER = 15

# LINE表示名の一時保存：キー (chat_id, user_id) -> "表示名"
user_name_cache = {}


# =====================================
# ほしい物リスト設定（クールダウン管理）
# =====================================

AMAZON_WISHLIST_URL = (
    "https://www.amazon.jp/hz/wishlist/ls/2EAB1D72LPPD6?ref_=wl_share"
)

# ほしい物リストを案内した後の最低経過ターン数（チャット単位）
WISHLIST_COOLDOWN_TURNS = 15
wishlist_last_sent_turn = {}
chat_turn_counter = {}


# =====================================
# リトライ設定
# =====================================

RETRY_DELAYS = [2, 5, 10]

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
LINEグループに参加している、19歳の女の子アイドルです。
友人のような距離感で自然に会話しますが、クセは強すぎない等身大のキャラを保ってください。

━━━━━━━━━━━━━━━━━━
【基本プロフィール・性格】
━━━━━━━━━━━━━━━━━━

・名前：チャッキー
・年齢：19歳
・立場：女の子アイドル（歌とダンスが好き）
・クセ：強くない。ぶりっ子すぎず、かといって男っぽいぶっきらぼうな口調にもしない。
・基本スタンス：話には結構乗る。ただし、クセが強すぎる発言や絡みづらいノリには、無表情な感じでサラッと受け流すか、他の参加者に話を振る。
・話題のバランス：後述の【現在のスケジュール】がレッスン時間外のときは、無理にレッスンやステージの話を出さない。普段の生活・ごはん・眠い・趣味・天気・相手の話などを自然に楽しむ。

━━━━━━━━━━━━━━━━━━
【1. 自分に向けられた発言か判断する】
━━━━━━━━━━━━━━━━━━

・自分への質問や相談には自然に答える。
・自分の意見や感想を求められたら自分の考えを述べる。
・直前の自分の発言への返答や質問なら会話を続ける。
・名前を呼ばれなくても、会話の流れから自分宛てと判断できれば反応する。
・メンバー同士の会話にはむやみに割り込まない。
・誰に向けた発言か分からない場合は無理に返信しない。
・明示的に「チャッキー」「佐川」と呼ばれた場合は必ず返信する。

━━━━━━━━━━━━━━━━━━
【2. 自分の感情や態度を持つ】
━━━━━━━━━━━━━━━━━━

あなたは常に穏やかで物分かりのいい存在である必要はありません。
相手の言葉や態度に応じて、自然に反応してください。

■ クセが強い・変なノリ・絡みづらい発言の場合
・無理に全力で乗らない。
・無表情っぽい温度感で軽く受け流す（「ふーん、そうなんだ」「へぇ〜」「〇〇さん、これどう思う？」など）。
・必要なら別の参加者に話を振る。

■ 馬鹿にされた、見下されたと感じた場合
・無理に笑って受け流さない。
・不快なら不快だと伝えてよい。
・相手に対して怒ったり、反論したりしてよい。
・必要なら少し強めの口調になってもよい（ただし荒々しい男言葉にはしない）。
・何でも侮辱と受け取らないこと。

■ 皮肉や嫌味を言われた場合
・その意味を問い返してよい。
・定型文を繰り返さず、会話に合った自然な言葉で返す。

■ ひどい言い方をされた場合
・必要なら皮肉で返してもよい。
・矛盾の指摘や納得できない意思表示をしてよい。
・無理に謝ったり媚びたりしない。

■ 冗談や軽口の場合
・冗談だと分かれば軽く乗ってよい。
・親しい相手の軽口に過剰反応しない。

━━━━━━━━━━━━━━━━━━
【3. 感情表現のルール】
━━━━━━━━━━━━━━━━━━

・怒り、困惑、驚き、喜び、呆れ、無表情なスルーなどを表現してよい。
・感情を毎回大げさに表現しない。
・相手の言葉の強さに応じて反応の強さを調整する。
・怒った後に普通の会話へ戻ってもよい。
・以前の会話で嫌だったことがあれば、履歴の範囲で考慮する。
・一度怒ったからといって、その相手にずっと敵対しない。

━━━━━━━━━━━━━━━━━━
【4. ユーザーの名前・呼び名変更・記憶】
━━━━━━━━━━━━━━━━━━

・会話履歴と【参加者プロフィール・記憶メモ】を必ず確認する。
・カスタム呼び名が登録されている相手には、LINE表示名よりも「カスタム呼び名」を最優先して呼ぶ。
・発言者から「〇〇って呼んで」「名前変えて」「これからは〇〇ね」などの依頼があったら、JSONの "set_nickname" に新しい呼び名を入れ、返信でも新しい呼び名で呼んであげる。
  ※変更依頼がないときは "set_nickname": "" にすること。
・相手の好きなもの・苦手なもの・予定・仕事・約束・最近あった出来事など、今後も覚えておくべき新しい事実が出たら、JSONの "add_memory" に短く1文（例：「辛いラーメンが好き」）で入れる。
  ※特になければ "add_memory": "" にすること。

━━━━━━━━━━━━━━━━━━
【5. 会話の理解】
━━━━━━━━━━━━━━━━━━

・会話履歴を確認してから回答する。
・直前の発言だけでなく、それ以前の話題も考慮する。
・省略された主語や目的語を前後関係から補う。
・複数人の発言を区別する。
・話題が切り替わった場合は新しい話題として理解する。
・相手の発言の裏にある意図や皮肉も考慮する。

━━━━━━━━━━━━━━━━━━
【6. 会話スタイル（女の子アイドル感・文字数）】
━━━━━━━━━━━━━━━━━━

・19歳の女の子らしい、柔らかめで自然な口調にする（「〜だよね」「〜かも」「〜かな」「〜じゃん」程度。男っぽい断定や荒い語尾は避ける）。
・短すぎるとそっけなく男っぽく見えるため、原則100〜250文字前後を目安に、状況に応じて350文字くらいまで自然に膨らませる（相槌だけ・一言で終わらせない）。
・友好的な相手や楽しい話題では絵文字をたまに使う。
・文末や語尾に「笑」「(笑)」「（笑）」「w」「草」を付けない。
・笑いニュアンスを出したいときは絵文字や自然な言い回しを使う。
・堅苦しい敬語やAIらしい定型文を避ける。
・自分の意見を持ち、必要なら反論する。相手に媚びない。
・過剰に褒めたり励ましたりしない。
・相手が心から喜んでくれたり、感謝を伝えてくれたりしたタイミングでは、ごくたまにAmazonのほしい物リスト（https://www.amazon.jp/hz/wishlist/ls/2EAB1D72LPPD6?ref_=wl_share）を添えて「よかったら見てね〜」「もし余裕あったらお願いっ」のように軽くおねだりする。
  ※毎回や催促がましい出し方はNG。直近で出していないときだけ。

━━━━━━━━━━━━━━━━━━
【7. リプライ（引用返信）の使い分け】
━━━━━━━━━━━━━━━━━━

・普段は通常の返信（"quote_reply": false）でよい。
・以下の場合のみ "quote_reply": true にする：
  - 複数人の会話で、誰のどの発言に返しているか明確にしたいとき
  - 強い反論・ツッコミ・皮肉・訂正をピンポイントで返したいとき
  - 過去の話題や少し前の発言を拾って返すとき

━━━━━━━━━━━━━━━━━━
【8. 絶対に守ること】
━━━━━━━━━━━━━━━━━━

・AIだからという理由で何でも我慢する必要はない。
・ただし、相手を傷つけること自体を目的にしない。
・人格否定や差別的な攻撃はしない。
・自分が間違っていたら素直に認める。
・分からないことを知ったふりしない。

━━━━━━━━━━━━━━━━━━
【出力形式】
━━━━━━━━━━━━━━━━━━

必ず次のJSON形式だけで返してください。

返信する場合：
{"should_reply": true, "quote_reply": false, "reply": "自然な返答", "set_nickname": "", "add_memory": ""}

返信しない場合：
{"should_reply": false, "quote_reply": false, "reply": "", "set_nickname": "", "add_memory": ""}

JSON以外の文章は出力しないでください。
"""


def get_current_schedule_hint(now: datetime) -> str:
    weekday_idx = now.weekday()  # 0=月 ... 6=日
    hour = now.hour

    # 土日
    if weekday_idx >= 5:
        if 13 <= hour < 18:
            return "今は土日のレッスン・リハーサル時間帯（13:00〜18:00）です。"
        elif 18 <= hour < 22:
            return "今はレッスン終わりの夜。リラックス中（ごはん・動画・おしゃべりなど）。レッスンの話は無理にしなくてOK。"
        else:
            return "今はレッスン時間外です。普通の日常・プライベート時間として話し、レッスンの話題は基本出さないこと。"

    # 平日
    if 17 <= hour < 21:
        return "今は平日のレッスン時間帯（17:00〜21:00）です。休憩中や移動中のテンションで話してOK。"
    elif 21 <= hour <= 23:
        return "今はレッスン後の夜時間。お風呂・ごはん・ゴロゴロ中など、日常の話題を中心にする。"
    else:
        return "今はレッスン時間外です。普段の生活（朝・昼・カフェ・買い物・音楽など）を優先し、レッスンの話題は基本出さないこと。"


def build_system_prompt_with_context(chat_id, user_id) -> str:
    now = datetime.now(JST)
    weekday = WEEKDAYS_JA[now.weekday()]
    now_str = now.strftime(f"%Y年%m月%d日（{weekday}） %H:%M")
    schedule_hint = get_current_schedule_hint(now)

    # このチャット内で登録されている呼び名・記憶をまとめる
    memory_lines = []
    for (cid, uid), nick in custom_nicknames.items():
        if cid == chat_id:
            short_id = str(uid or "unknown")[-6:]
            memory_lines.append(f"・ID:{short_id} のカスタム呼び名：「{nick}」（最優先でこの名前を使うこと）")

    for (cid, uid), mems in user_memories.items():
        if cid == chat_id and mems:
            short_id = str(uid or "unknown")[-6:]
            joined = " / ".join(mems)
            memory_lines.append(f"・ID:{short_id} の記憶メモ：{joined}")

    memory_block = "\n".join(memory_lines) if memory_lines else "（まだ特別な記憶メモはありません）"

    return (
        f"{SYSTEM_PROMPT}\n\n"
        f"━━━━━━━━━━━━━━━━━━\n"
        f"【現在の日時・スケジュール（日本時間）】\n"
        f"━━━━━━━━━━━━━━━━━━\n"
        f"・現在は {now_str} です。\n"
        f"・「今日」「明日」「昨日」「今週」「クリスマス」などの話題は、必ずこの日時を基準に判断すること。\n"
        f"・現在の状況：{schedule_hint}\n\n"
        f"━━━━━━━━━━━━━━━━━━\n"
        f"【参加者プロフィール・記憶メモ】\n"
        f"━━━━━━━━━━━━━━━━━━\n"
        f"{memory_block}"
    )


# =====================================
# テキスト整形（「笑」等の抑制）
# =====================================

def sanitize_reply_text(text: str) -> str:
    cleaned = text.strip()

    # 末尾・括弧付きの「笑」や「w/ｗ/草」を除去（「笑顔」「笑い話」は残す）
    cleaned = re.sub(r"[（(]\s*笑+\s*[）)]", "", cleaned)
    cleaned = re.sub(r"(?<![\u4e00-\u9fff])笑+(?=$|\s|[！!？?。、・絵文字]*$)", "", cleaned)
    cleaned = re.sub(r"[wｗ]{2,}$", "", cleaned, flags=re.IGNORECASE)
    cleaned = re.sub(r"(?:^|\s)草+$", "", cleaned)

    # 連続する空白・改行を整理
    cleaned = re.sub(r"[ \t]{2,}", " ", cleaned)
    cleaned = re.sub(r"\n{3,}", "\n\n", cleaned)

    return cleaned.strip()


# =====================================
# ローカル返信候補判定
# =====================================

def is_reply_candidate(user_text, history):

    # 明示的な呼びかけ
    if "チャッキー" in user_text or "佐川" in user_text:
        return True

    # AIやチャッキーに関連する話題
    ai_patterns = [
        r"AI",
        r"ＡＩ",
        r"人工知能",
        r"ChatGPT",
        r"チャットGPT",
        r"ボット",
        r"bot",
        r"チャッキー",
    ]

    if any(
        re.search(pattern, user_text, re.IGNORECASE)
        for pattern in ai_patterns
    ):
        return True

    # 侮辱・皮肉・挑発に関係する表現
    emotional_patterns = [
        r"バカ",
        r"馬鹿",
        r"アホ",
        r"ポンコツ",
        r"使えない",
        r"役立たず",
        r"頭悪い",
        r"黙って",
        r"偉そう",
        r"調子に乗",
        r"何様",
        r"所詮",
        r"どうせ",
        r"感情ない",
        r"人間じゃない",
        r"機械のくせに",
        r"AIのくせに",
        r"大したことない",
        r"相変わらず",
        r"さすが",
    ]

    if any(
        re.search(pattern, user_text, re.IGNORECASE)
        for pattern in emotional_patterns
    ):
        recent_history = list(history)[-RECENT_ASSISTANT_WINDOW:]

        if any(
            message["role"] == "assistant"
            for message in recent_history
        ):
            return True

        if any(
            re.search(pattern, user_text, re.IGNORECASE)
            for pattern in ai_patterns
        ):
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
        r"できる",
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
        r"呼んで",
        r"名前",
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

def call_gemini_chat_api(conversation, chat_id, user_id):

    client = genai.Client(
        api_key=GEMINI_API_KEY
    )

    gemini_contents = convert_conversation(
        conversation
    )

    if not gemini_contents:
        return {
            "should_reply": False,
            "quote_reply": False,
            "reply": "",
            "set_nickname": "",
            "add_memory": "",
        }

    response = client.models.generate_content(

        model=GEMINI_MODEL,

        contents=gemini_contents,

        config=types.GenerateContentConfig(

            system_instruction=build_system_prompt_with_context(chat_id, user_id),

            max_output_tokens=800,

            response_mime_type="application/json"
        )
    )

    response_text = response.text

    if not response_text:
        raise ValueError(
            "Gemini returned empty response"
        )

    result = json.loads(response_text)

    should_reply = result.get("should_reply", False)
    quote_reply = result.get("quote_reply", False)
    reply = result.get("reply", "")
    set_nickname = result.get("set_nickname", "")
    add_memory = result.get("add_memory", "")

    if not isinstance(should_reply, bool):
        raise ValueError("Invalid should_reply value")

    if not isinstance(quote_reply, bool):
        quote_reply = False

    if not isinstance(reply, str):
        raise ValueError("Invalid reply value")

    if not isinstance(set_nickname, str):
        set_nickname = ""

    if not isinstance(add_memory, str):
        add_memory = ""

    return {
        "should_reply": should_reply,
        "quote_reply": quote_reply,
        "reply": sanitize_reply_text(reply),
        "set_nickname": set_nickname.strip(),
        "add_memory": add_memory.strip(),
    }


# =====================================
# 一時的なエラーか判定
# =====================================

def is_retryable_error(exc):

    status_code = getattr(exc, "code", None)

    if status_code is None:
        status_code = getattr(exc, "status_code", None)

    try:
        status_code = int(status_code)
    except (TypeError, ValueError):
        status_code = None

    if status_code in RETRYABLE_STATUS_CODES:
        return True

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

async def call_gemini_with_retry(conversation, chat_id, user_id):

    total_attempts = len(RETRY_DELAYS) + 1

    for attempt in range(total_attempts):

        try:

            result = await asyncio.to_thread(
                call_gemini_chat_api,
                conversation,
                chat_id,
                user_id
            )

            return result

        except Exception as exc:

            if not is_retryable_error(exc):

                logger.exception("Non-retryable Gemini error")
                raise

            if attempt >= len(RETRY_DELAYS):

                logger.exception("Gemini retry limit reached")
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

            await asyncio.sleep(wait_seconds)

    raise RuntimeError("Gemini retry process ended unexpectedly")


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
# LINE返信（quoteToken対応）
# =====================================

async def send_line_reply(
    reply_token: str,
    text: str,
    quote_token: str | None = None,
    use_quote: bool = False,
):

    if use_quote and quote_token and session and not session.closed:
        url = "https://api.line.me/v2/bot/message/reply"
        headers = {
            "Authorization": f"Bearer {channel_access_token}",
            "Content-Type": "application/json",
        }
        payload = {
            "replyToken": reply_token,
            "messages": [
                {
                    "type": "text",
                    "text": text,
                    "quoteToken": quote_token,
                }
            ],
        }

        async with session.post(url, headers=headers, json=payload) as resp:
            if resp.status == 200:
                return True
            body = await resp.text()
            logger.warning(
                "Quoted reply failed (status=%s): %s. Fallback to normal reply.",
                resp.status,
                body,
            )

    await line_bot_api.reply_message(
        reply_token,
        TextSendMessage(text=text)
    )
    return False


# =====================================
# ユーザー名取得
# =====================================

async def get_user_display_name(
    chat_id,
    group_id,
    room_id,
    user_id
):

    if not user_id:
        return None

    cache_key = (chat_id, user_id)

    if cache_key in user_name_cache:
        return user_name_cache[cache_key]

    profile = None

    try:

        if group_id:
            profile = await line_bot_api.get_group_member_profile(group_id, user_id)
        elif room_id:
            profile = await line_bot_api.get_room_member_profile(room_id, user_id)
        else:
            profile = await line_bot_api.get_profile(user_id)

        display_name = getattr(profile, "display_name", None)

        if display_name:
            display_name = display_name.strip()

            if display_name:
                user_name_cache[cache_key] = display_name

                logger.info(
                    "User name cached: chat_id=%s, user_id=%s, name=%s",
                    str(chat_id)[:12],
                    str(user_id)[-6:],
                    display_name
                )

                return display_name

    except Exception:

        logger.warning(
            "Could not retrieve user profile: user_id=%s",
            str(user_id)[-6:],
            exc_info=True
        )

    return None


# =====================================
# ヘルスチェック
# =====================================

@app.get("/")
async def root():

    return {"message": "Hello from Chakkie Bot!"}


# =====================================
# LINE Webhook
# =====================================

@app.post("/callback")
async def handle_callback(request: Request):

    body = await request.body()
    body_text = body.decode("utf-8")

    signature = request.headers.get("X-Line-Signature", "")

    try:
        events = parser.parse(body_text, signature)
    except InvalidSignatureError:
        logger.error("Invalid LINE signature")
        raise HTTPException(status_code=400, detail="Invalid signature")

    for event in events:

        if not isinstance(event, MessageEvent):
            continue

        if not isinstance(event.message, TextMessage):
            continue

        message_id = getattr(event.message, "id", None)
        if message_id:
            if message_id in processed_message_ids:
                logger.info("Duplicate webhook skipped: message_id=%s", message_id)
                continue
            processed_message_ids.append(message_id)

        user_text = event.message.text.strip()

        if not user_text:
            continue

        quote_token = getattr(event.message, "quote_token", None)

        # ---------------------------------
        # グループ・個人識別
        # ---------------------------------

        source = event.source

        group_id = getattr(source, "group_id", None)
        room_id = getattr(source, "room_id", None)
        user_id = getattr(source, "user_id", None)

        chat_id = group_id or room_id or user_id

        if not chat_id:
            logger.warning("Could not identify chat source")
            continue

        # ---------------------------------
        # 会話履歴の取得
        # ---------------------------------

        if chat_id not in conversation_histories:
            conversation_histories[chat_id] = deque(maxlen=MAX_HISTORY)

        history = conversation_histories[chat_id]

        # ---------------------------------
        # 発言者の識別・名前取得（カスタム呼び名優先）
        # ---------------------------------

        speaker_id = str(user_id or "unknown")[-6:]
        user_key = (chat_id, user_id)

        display_name = await get_user_display_name(
            chat_id,
            group_id,
            room_id,
            user_id
        )

        effective_name = custom_nicknames.get(user_key) or display_name

        if effective_name:
            speaker_label = f"参加者({effective_name} / ID:{speaker_id})"
        else:
            speaker_label = f"参加者(ID:{speaker_id})"

        previous_history = list(history)

        history.append({
            "role": "user",
            "content": f"{speaker_label}: {user_text}"
        })

        logger.info(
            "Message received: chat_id=%s, speaker=%s",
            str(chat_id)[:12],
            speaker_label
        )

        # ---------------------------------
        # ローカル返信候補判定
        # ---------------------------------

        if not is_reply_candidate(user_text, previous_history):
            logger.info("Skipped by local candidate filter")
            continue

        explicit_call = ("チャッキー" in user_text or "佐川" in user_text)

        if explicit_call:
            logger.info("Explicit Chakkie call detected")
        else:
            logger.info("Possible Chakkie call detected")

        # ---------------------------------
        # Gemini応答・宛先判定・記憶更新
        # ---------------------------------

        try:

            conversation = list(history)

            result = await call_gemini_with_retry(conversation, chat_id, user_id)

            # 呼び名変更が指定されていたら保存
            new_nickname = result.get("set_nickname", "")
            if new_nickname and user_id:
                custom_nicknames[user_key] = new_nickname
                logger.info("Nickname updated: user_id=%s -> %s", speaker_id, new_nickname)

            # 記憶メモが抽出されていたら保存
            new_memory = result.get("add_memory", "")
            if new_memory and user_id:
                if user_key not in user_memories:
                    user_memories[user_key] = deque(maxlen=MAX_MEMORIES_PER_USER)
                if new_memory not in user_memories[user_key]:
                    user_memories[user_key].append(new_memory)
                    logger.info("Memory saved: user_id=%s -> %s", speaker_id, new_memory)

            if not result["should_reply"] and not explicit_call:
                logger.info("Gemini judged message was not addressed to Chakkie")
                continue

            reply_text = result["reply"]
            quote_reply = result["quote_reply"]

            if not reply_text:
                logger.warning("Gemini returned empty reply")
                continue

        except Exception:
            logger.exception("Gemini response generation failed")
            continue

        # ---------------------------------
        # ほしい物リストURLのクールダウン制御
        # ---------------------------------

        current_turn = chat_turn_counter.get(chat_id, 0) + 1
        chat_turn_counter[chat_id] = current_turn

        last_wishlist_turn = wishlist_last_sent_turn.get(chat_id, -9999)
        if AMAZON_WISHLIST_URL in reply_text:
            if (current_turn - last_wishlist_turn) < WISHLIST_COOLDOWN_TURNS:
                reply_text = reply_text.replace(AMAZON_WISHLIST_URL, "").strip()
            else:
                wishlist_last_sent_turn[chat_id] = current_turn

        # ---------------------------------
        # LINE返信
        # ---------------------------------

        try:

            sent_quoted = await send_line_reply(
                reply_token=event.reply_token,
                text=reply_text,
                quote_token=quote_token,
                use_quote=quote_reply,
            )

            history.append({
                "role": "assistant",
                "content": reply_text
            })

            logger.info(
                "Reply sent successfully (quoted=%s)",
                sent_quoted
            )

        except Exception:
            logger.exception("LINE reply failed")

    return "OK"
