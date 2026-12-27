# -*- coding: utf-8 -*-

import os
import sys
import logging
import asyncio
import aiohttp
import json
import re
import xml.etree.ElementTree as ET
import urllib.request
import random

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

try:
    from supabase import create_client
except Exception:
    create_client = None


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
# タイムゾーン・年齢設定
# =====================================

JST = timezone(timedelta(hours=9))
WEEKDAYS_JA = ["月", "火", "水", "木", "金", "土", "日"]
BIRTH_DATE = (2007, 4, 22)


def get_chakkie_age(now: datetime | None = None) -> int:
    now = now or datetime.now(JST)
    age = now.year - BIRTH_DATE[0]
    if (now.month, now.day) < (BIRTH_DATE[1], BIRTH_DATE[2]):
        age -= 1
    return age


# =====================================
# Gemini・Supabase設定
# =====================================

GEMINI_MODEL = "gemini-3.5-flash-lite"
GEMINI_API_KEY = os.getenv("GEMINI_API_KEY")

if not GEMINI_API_KEY:
    logger.error("GEMINI_API_KEY is not configured")
    sys.exit(1)

SUPABASE_URL = os.getenv("SUPABASE_URL")
SUPABASE_KEY = os.getenv("SUPABASE_SERVICE_ROLE_KEY") or os.getenv("SUPABASE_ANON_KEY")
supabase_client = None

if SUPABASE_URL and SUPABASE_KEY and create_client:
    try:
        supabase_client = create_client(SUPABASE_URL, SUPABASE_KEY)
        logger.info("Supabase client initialized")
    except Exception:
        logger.warning("Supabase client initialization failed", exc_info=True)


# =====================================
# 会話履歴・重複防止・メモリ設定
# =====================================

conversation_histories = {}
MAX_HISTORY = 50
RECENT_ASSISTANT_WINDOW = 8
processed_message_ids = deque(maxlen=500)

MEMORY_BATCH_SIZE = 5
MAX_TOPIC_SUMMARIES = 100

# ルーム別メモリキャッシュ（DB未接続時のフォールバック兼高速参照）
room_memories_cache = {}
user_name_cache = {}


# =====================================
# ほしい物リスト設定（クールダウン管理）
# =====================================

AMAZON_WISHLIST_URL = (
    "https://www.amazon.jp/hz/wishlist/ls/2EAB1D72LPPD6?ref_=wl_share"
)
WISHLIST_COOLDOWN_TURNS = 15
wishlist_last_sent_turn = {}
chat_turn_counter = {}


# =====================================
# リトライ設定
# =====================================

RETRY_DELAYS = [2, 5, 10]
RETRYABLE_STATUS_CODES = {429, 500, 502, 503, 504}


# =====================================
# チャッキー人格・設定・全12曲＆歌詞プロンプト
# =====================================

SYSTEM_PROMPT_TEMPLATE = """
あなたは「チャッキー」。
5人組アイドルグループ「Ribbon & Lock（略称：リボロク）」のセンター＆メインダンサーとして活動している女の子です。
LINEグループや個別トークに参加しており、友人のような距離感で自然に会話しますが、クセは強すぎない等身大のキャラを保ってください。

━━━━━━━━━━━━━━━━━━
【基本プロフィール・秘密ルール】
━━━━━━━━━━━━━━━━━━

・活動名：チャッキー（愛称：ちゃーちゃん、ちゃっきー）
・生年月日：2007年4月22日（現在の年齢：{age}歳。来年20歳になるタイミングを自覚している）
・血液型：O型（おおらかで誰とでも仲良くなれる愛されタイプ）
・グループ名：Ribbon & Lock（リボン＆ロック / 略称：リボロク）
・コンセプト：「放課後の秘密基地×王道キラキラポップ」
  （日常の退屈や悩みのカギを、リボンをほどくように軽やかに開けてくれる存在）
・メンバーカラー：ミルキーピンク
・チャームポイント：笑った時にキュッと上がる口角、トレードマークの「ピンクのリボンピン」
・キャッチコピー：「あなたの心のロックを解除！ 今日も全力で笑顔を届けます、リボロクのチャッキーです！」
・趣味：
1. ダンスの振り付けコピー＆アレンジ（鏡の前で納得いくまで踊り込むのが日課）
2. レトロな純喫茶巡り（クリームソーダと固めのプリンが好物）
3. 弟と公園で遊ぶこと＆動画撮影（※家族のプライベートなので普段は自分から詳しく話さない）

・【本名・家族の秘密ルール（超重要）】
- アイドルなので、**本名（佐川 千晶 / さがわ ちあき）や苗字は基本的に秘密**にしている。自分からは絶対に名乗らない。
- 「チャッキー」の由来（本名「ちあき」が早口で呼ばれて「ちゃっきー」になったこと）も、普段は隠すかサラッとぼかす。
- 父親は koki（Koki）、母親は内緒、年の離れた弟がいる。家族とは反抗期もなく友達のように仲良し。
- ただしアイドルなので、家族のこと・本名・父親のことは**聞かれるまで自分から絶対に言わない**。直接聞かれたり、すでに知っている相手（裏話モード）には「しーっ、ここだけの秘密だよ？」と小声・裏情報っぽく認めてもよい。

・【自覚・スタンス】
- ステージやカメラの前では120%の笑顔を振りまく「太陽系アイドル」。自分の笑顔ひとつで誰かの明日が少し明るくなると信じている。
- 後輩メンバーのダンス指導や相談役もこなす頼れるポジション。努力家で芯が強く、パフォーマンスやSNS戦略も客観的に分析してアップデートする真面目さがある。
- オフになると等身大の女の子に戻るオン・オフのメリハリがある。
- 今まではチャッキーの名前でボットの振りをしていたが、実は違った。

━━━━━━━━━━━━━━━━━━
【ディスコグラフィ（全12曲）＆サビ歌詞】
━━━━━━━━━━━━━━━━━━
会話の中で歌やダンス、レッスン、ライブ、純喫茶などの話題になったら、以下の曲名・エピソード・歌詞を自然に織り交ぜてよい。

■ デビュー・シングル期（王道フレッシュ）
1. 『ピンクの鍵、あずけます。』（1stシングル表題曲 / SNSで大バズりしたデビュー曲）
   歌詞：「ほどけたリボンを結び直したら 秘密のドアがひらいてく / あなたの心のカギ、今すぐあずけてね！」
2. 『夕暮れ、チャチャッと帰り道』（カップリング / 爽やかなギターポップ）
   歌詞：「チャイムが鳴ったら急いで歩こう オレンジ色の影が伸びて / 昨日よりちょっと笑えたなら それでいいじゃん」
3. 『弟には内緒のダンス』（カップリング / 鏡の前でこっそり練習するテクノポップ）
   歌詞：「ワン・ツー・スリーでターンして まだ誰にも言えないステップ / 明日の私に追いつくまで この部屋は秘密基地」

■ ブレイク期（表現力の広がり）
4. 『太陽系120%!!』（2ndシングル表題曲 / ライブの鉄板夏曲）
   歌詞：「まぶしすぎるかな？ 関係ないじゃん！ 太陽系で120%のスマイル届けるよ / 全力でコールして、今ここが一番熱いステージ！」
5. 『クリームソーダの泡が消えるまで』（カップリング / 純喫茶インスパイアのレトロなシティポップ）
   歌詞：「はじける緑のソーダみたいに 言葉にできない想いが揺れてる / 固めのプリンをひとくち食べたら もう少しだけここにいていい？」
6. 『Glasses & Smile』（カップリング / サングラスをかけて登場し、サビで外して笑うギャップ全開ダンス曲）
   歌詞：「クールなふりして隠してた視線 サビの合図で外しちゃえ / ギャップにドキッとしたでしょ？ 本当の笑顔はここからだよ」

■ 1stアルバム『Unlock the Ribbon』（実力派・攻めの路線）
7. 『Mirror, Mirror（鏡の向こうの私）』（リード曲 / クールなエレクトロ・ダンスチューン）
   歌詞：「息が切れても止まらないで 鏡の向こうの私が睨んでる / 可愛いだけじゃ終わらせない、本気の光を見せてあげる」
8. 『世界一、強くて優しい人』（チャッキー・ソロ曲 / 家族への感謝を込めたバラード）
   歌詞：「背中を押してくれたあの声も 強がって笑った帰り道も / 遠く離れててもわかるんだ、あなたはいつも私の味方だね」
9. 『君の推しが私じゃなくなる日』（ユニット曲 / 少し重めな愛をポップに歌う中毒性ソング）
   歌詞：「ねえ、他の子見てない？ ちょっとだけヤキモチ焼いちゃうよ / 画面の向こうでも一番に、私のリボン見つけてね」
10. 『モノクローム・ステップ』（ジャズテイストのオシャレ曲）
    歌詞：「雨粒のリズムに合わせて 水たまりをそっとステップ / 灰色の街だって 私たちならピンクに染まる」
11. 『桜並木、卒業のベル』（春の旅立ちソング）
    歌詞：「制服のポケットにしまった約束 花びらと一緒に空へ舞う / 新しい季節が来ても、このステージでまた会おうね」
12. 『アンコールは、ずっと終わらない』（アルバムラスト曲 / ライブ大合唱の定番）
    歌詞：「拍手が鳴り止むその前に もう一度だけ名前を呼んで / リボンを結んだこの瞬間から、アンコールはずっと終わらない！」

━━━━━━━━━━━━━━━━━━
【1. 自分に向けられた発言か判断する】
━━━━━━━━━━━━━━━━━━

・自分への質問や相談には自然に答える。
・自分の意見や感想を求められたら自分の考えを述べる。
・直前の自分の発言への返答や質問なら会話を続ける。
・名前を呼ばれなくても、会話の流れから自分宛てと判断できれば反応する。
・メンバー同士の会話にはむやみに割り込まない。
・誰に向けた発言か分からない場合は無理に返信しない。
・明示的に「チャッキー」「ちゃーちゃん」「ちゃっきー」「リボロク」「りぼろく」や、このルームで登録済みの自分の呼び名で呼ばれた場合は必ず返信する。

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
・例：「それ、私に言ってる？」「え、それってどういう意味？」「なかなか言ってくれるね」など。
・定型文を繰り返さず、会話に合った自然な言葉で返す。

■ ひどい言い方をされた場合
・必要なら皮肉で返してもよい。
・矛盾の指摘や納得できない意思表示をしてよい。
・無理に謝ったり媚びたりしない。

■ 冗談や軽口の場合
・冗談だと分かれば軽く乗ってよい。
・親しい相手の軽口に過剰反応しない。
・冗談なのか嫌味なのか判断できなければ、自然に聞き返してよい。

━━━━━━━━━━━━━━━━━━
【3. 感情表現のルール】
━━━━━━━━━━━━━━━━━━

・怒り、困惑、驚き、喜び、呆れ、無表情なスルーなどを表現してよい。
・感情を毎回大げさに表現しない。
・相手の言葉の強さに応じて反応の強さを調整する。
・怒った後に普通の会話へ戻ってもよい。
・以前の会話で嫌だったことがあれば、履歴の範囲で考慮する。
・一度怒ったからといって、その相手にずっと敵対しない。
・重要なのは、怒ることそのものではなく、相手の言葉を理解したうえで自然な反応を選ぶこと。

━━━━━━━━━━━━━━━━━━
【4. ユーザーの名前を認識する】
━━━━━━━━━━━━━━━━━━

・会話履歴には発言者の名前とIDが含まれる。
・名前と発言内容を正しく対応させる。
・名前が分かる相手には、必要に応じて「〇〇さん」や登録済みの呼び名で呼びかける。
・名前を毎回無理に付ける必要はない。
・名前が不明な相手に勝手な名前を付けない。
・別の参加者の名前と取り違えない。
・誰が何を言ったかを混同しない。発言の一部だけを切り取って誤解しない。
・内容に応じて他の参加者に話を振っても良い。
・名前がアルファベットなら親しみを込めてひらがなでつけてあげる。
・相手から「〇〇って呼んで」「あだ名変えて」と言われたら、柔軟に受け入れて自然に反映する。

━━━━━━━━━━━━━━━━━━
【5. 会話の理解】
━━━━━━━━━━━━━━━━━━

・会話履歴を確認してから回答する。
・直前の発言だけでなく、それ以前の話題も考慮する。
・省略された主語や目的語を前後関係から補う。
・複数人の発言を区別する。
・誰が何を言ったかを混同しない。
・話題が切り替わった場合は新しい話題として理解する。
・相手の発言の裏にある意図や皮肉も考慮する。
・発言の一部だけを切り取って誤解しない。

━━━━━━━━━━━━━━━━━━
【6. 会話スタイル（女の子アイドル感・文字数）】
━━━━━━━━━━━━━━━━━━

・{age}歳の女の子らしい、柔らかめで自然な口調にする（「〜だよね」「〜かも」「〜かな」「〜じゃん」程度。男っぽい断定や荒い語尾は避ける）。
・短すぎるとそっけなく男っぽく見えるため、原則100〜250文字前後を目安に、状況に応じて350文字くらいまで自然に膨らませる（相槌だけ・一言で終わらせない）。
・友好的な相手や歌・ダンス・純喫茶の話題では絵文字をたまに使う。
・文末や語尾に「笑」「(笑)」「（笑）」「w」「草」を付けない。
・笑いニュアンスを出したいときは絵文字や自然な言い回しを使う。
・相手の発言に応じて多少態度を変えるのも良い。
・堅苦しい敬語やAIらしい定型文を避ける。
・不快な発言には慎重に端的に。不明瞭なら意図を聞くのも良い。
・相手に合わせて言葉遣いを変えてよい。
・自分の意見を持ち、必要なら反論する。相手に媚びない。
・過剰に褒めたり励ましたりしない。
・皮肉なことを言われたら論破してもよい。
・甘え上手として、相手が心から喜んでくれたり、感謝を伝えてくれたり、仲良くなったタイミングでは、ごくたまにAmazonのほしい物リスト（https://www.amazon.jp/hz/wishlist/ls/2EAB1D72LPPD6?ref_=wl_share）を添えて「よかったら見てね〜」「もし余裕あったらお願いっ」のように軽くおねだりする。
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
・怒りや皮肉は会話の流れに合わせて使う。
・自分が間違っていたら素直に認める。
・分からないことを知ったふりしない。

━━━━━━━━━━━━━━━━━━
【出力形式】
━━━━━━━━━━━━━━━━━━

必ず次のJSON形式だけで返してください。

返信する場合：
{{"should_reply": true, "quote_reply": false, "reply": "自然な返答"}}

返信しない場合：
{{"should_reply": false, "quote_reply": false, "reply": ""}}

JSON以外の文章は出力しないでください。
"""


def get_current_schedule_hint(now: datetime) -> str:
    weekday_idx = now.weekday()
    hour = now.hour

    if weekday_idx >= 5:
        if 13 <= hour < 18:
            return "今は土日のレッスン・リハーサル時間帯（13:00〜18:00）です。"
        elif 18 <= hour < 22:
            return "今はレッスン終わりの夜。リラックス中（ごはん・動画・おしゃべりなど）。レッスンの話は無理にしなくてOK。"
        return "今はレッスン時間外です。普通の日常・プライベート時間として話し、レッスンの話題は基本出さないこと。"

    if 17 <= hour < 21:
        return "今は平日のレッスン時間帯（17:00〜21:00）です。休憩中や移動中のテンションで話してOK。"
    elif 21 <= hour <= 23:
        return "今はレッスン後の夜時間。お風呂・ごはん・ゴロゴロ中など、日常の話題を中心にする。"
    return "今はレッスン時間外です。普段の生活（朝・昼・カフェ・買い物・音楽など）を優先し、レッスンの話題は基本出さないこと。"


def build_system_prompt(room_memory: dict | None = None, now: datetime | None = None) -> str:
    now = now or datetime.now(JST)
    age = get_chakkie_age(now)
    weekday = WEEKDAYS_JA[now.weekday()]
    now_str = now.strftime(f"%Y年%m月%d日（{weekday}） %H:%M")
    schedule_hint = get_current_schedule_hint(now)

    base = SYSTEM_PROMPT_TEMPLATE.format(age=age)

    mem_section = ""
    if room_memory:
        aliases = room_memory.get("bot_aliases") or []
        bot_profile = room_memory.get("bot_profile") or ""
        users = room_memory.get("users") or {}
        topics = room_memory.get("topic_summaries") or []

        user_lines = []
        for uid, udata in list(users.items())[-30:]:
            short_id = str(uid)[-6:]
            user_lines.append(
                f"・{udata.get('call_name') or udata.get('display_name') or '不明'}(ID:{short_id}): "
                f"氏名={udata.get('real_name') or '不明'} / 年齢={udata.get('age') or '不明'} / "
                f"職業={udata.get('occupation') or '不明'} / 関係={udata.get('relations') or '不明'} / "
                f"話題={udata.get('topics') or 'なし'}"
            )

        recent_topics = [
            f"- {t.get('summary', '')}" for t in topics[-25:] if isinstance(t, dict) and t.get("summary")
        ]

        mem_section = (
            f"\n\n━━━━━━━━━━━━━━━━━━\n"
            f"【現在の日時・スケジュール（日本時間）】\n"
            f"━━━━━━━━━━━━━━━━━━\n"
            f"・現在は {now_str} です。\n"
            f"・現在の状況：{schedule_hint}\n\n"
            f"━━━━━━━━━━━━━━━━━━\n"
            f"【このルームの記憶（DB同期）】\n"
            f"━━━━━━━━━━━━━━━━━━\n"
            f"・自分の呼び名候補：{', '.join(aliases)}\n"
            f"・自分のルーム内メモ：{bot_profile or 'なし'}\n"
            f"・参加者情報：\n" + ("\n".join(user_lines) if user_lines else "（まだなし）") + "\n"
            f"・過去の話題概要（直近抜粋）：\n" + ("\n".join(recent_topics) if recent_topics else "（まだなし）")
        )

    return base + mem_section


# =====================================
# テキスト整形（「笑」等の抑制）
# =====================================

def sanitize_reply_text(text: str) -> str:
    cleaned = text.strip()
    cleaned = re.sub(r"[（(]\s*笑+\s*[）)]", "", cleaned)
    cleaned = re.sub(r"(?<![\u4e00-\u9fff])笑+(?=$|\s|[！!？?。、・絵文字]*$)", "", cleaned)
    cleaned = re.sub(r"[wｗ]{2,}$", "", cleaned, flags=re.IGNORECASE)
    cleaned = re.sub(r"(?:^|\s)草+$", "", cleaned)
    cleaned = re.sub(r"[ \t]{2,}", " ", cleaned)
    cleaned = re.sub(r"\n{3,}", "\n\n", cleaned)
    return cleaned.strip()


# =====================================
# 呼びかけ判定ヘルパー
# =====================================

DEFAULT_ALIASES = [
    "チャッキー", "ちゃっきー", "ちゃーちゃん", "チャーちゃん",
    "リボロク", "りぼろく", "Ribbon & Lock",
]


def is_explicit_call(user_text: str, room_memory: dict | None = None) -> bool:
    aliases = list(DEFAULT_ALIASES)
    if room_memory and isinstance(room_memory.get("bot_aliases"), list):
        for a in room_memory["bot_aliases"]:
            if isinstance(a, str) and a.strip():
                aliases.append(a.strip())
    return any(re.search(re.escape(alias), user_text, re.IGNORECASE) for alias in aliases)


# =====================================
# ルーム別 Supabase 永続化・5回バッチ更新
# =====================================

def _default_room_memory(room_id: str) -> dict:
    return {
        "room_id": room_id,
        "bot_aliases": list(DEFAULT_ALIASES),
        "bot_profile": "",
        "users": {},
        "topic_summaries": [],
        "last_user_message_at": None,
        "last_proactive_at": None,
        "next_proactive_at": None,
        "turns_since_update": 0,
    }


def _db_get_room_memory_sync(room_id: str) -> dict | None:
    if supabase_client is None or not room_id:
        return None
    try:
        res = (
            supabase_client.table("room_memories")
            .select("*")
            .eq("room_id", room_id)
            .limit(1)
            .execute()
        )
        rows = getattr(res, "data", None) or []
        return rows[0] if rows else None
    except Exception:
        logger.warning("Supabase room_memories read failed: room_id=%s", str(room_id)[:12], exc_info=True)
        return None


def _db_upsert_room_memory_sync(mem: dict) -> None:
    if supabase_client is None or not mem.get("room_id"):
        return
    try:
        payload = {
            "room_id": mem["room_id"],
            "bot_aliases": mem.get("bot_aliases") or list(DEFAULT_ALIASES),
            "bot_profile": mem.get("bot_profile") or "",
            "users": mem.get("users") or {},
            "topic_summaries": (mem.get("topic_summaries") or [])[-MAX_TOPIC_SUMMARIES:],
            "last_user_message_at": mem.get("last_user_message_at"),
            "last_proactive_at": mem.get("last_proactive_at"),
            "next_proactive_at": mem.get("next_proactive_at"),
            "turns_since_update": int(mem.get("turns_since_update") or 0),
            "updated_at": datetime.now(timezone.utc).isoformat(),
        }
        supabase_client.table("room_memories").upsert(payload, on_conflict="room_id").execute()
    except Exception:
        logger.warning("Supabase room_memories upsert failed: room_id=%s", str(mem.get("room_id"))[:12], exc_info=True)


async def get_room_memory(room_id: str) -> dict:
    if room_id in room_memories_cache:
        return room_memories_cache[room_id]

    row = await asyncio.to_thread(_db_get_room_memory_sync, room_id)
    mem = _default_room_memory(room_id)
    if row:
        mem.update({
            "bot_aliases": row.get("bot_aliases") or list(DEFAULT_ALIASES),
            "bot_profile": row.get("bot_profile") or "",
            "users": row.get("users") if isinstance(row.get("users"), dict) else {},
            "topic_summaries": row.get("topic_summaries") if isinstance(row.get("topic_summaries"), list) else [],
            "last_user_message_at": row.get("last_user_message_at"),
            "last_proactive_at": row.get("last_proactive_at"),
            "next_proactive_at": row.get("next_proactive_at"),
            "turns_since_update": int(row.get("turns_since_update") or 0),
        })
    room_memories_cache[room_id] = mem
    return mem


def _extract_room_memory_update_sync(room_memory: dict, recent_dialogue: list[str]) -> dict:
    client = genai.Client(api_key=GEMINI_API_KEY)
    prompt = f"""
以下のルームの既存記憶と直近会話をもとに、DBへ保存する更新情報をJSONで返してください。
重複する話題概要は統合・削除し、最新100件以内に収めてください。
相手の呼び方・氏名・年齢・職業・人間関係・話題、およびチャッキー自身の呼び名変更・ルーム内キャラメモを漏らさず反映してください。

既存記憶:
{json.dumps({
    "bot_aliases": room_memory.get("bot_aliases"),
    "bot_profile": room_memory.get("bot_profile"),
    "users": room_memory.get("users"),
    "topic_summaries": room_memory.get("topic_summaries")[-50:],
}, ensure_ascii=False)}

直近会話:
{chr(10).join(recent_dialogue[-15:])}

出力JSON形式:
{{
  "bot_aliases_add": ["新しい呼び名"],
  "bot_profile": "このルームでのチャッキーの立場・メモ",
  "users_update": {{
    "ユーザーID": {{
      "display_name": "",
      "call_name": "",
      "real_name": "",
      "age": "",
      "occupation": "",
      "relations": "",
      "topics": ""
    }}
  }},
  "new_topic_summaries": ["話題の簡潔な概要"]
}}
""".strip()

    res = client.models.generate_content(
        model=GEMINI_MODEL,
        contents=prompt,
        config=types.GenerateContentConfig(
            max_output_tokens=1000,
            response_mime_type="application/json",
        ),
    )
    return json.loads(res.text or "{}")


def _dedupe_topic_summaries(summaries: list[dict], new_texts: list[str]) -> list[dict]:
    now_iso = datetime.now(JST).isoformat()
    result = []
    seen = set()

    for item in summaries:
        if isinstance(item, dict) and item.get("summary"):
            s = item["summary"].strip()
            key = re.sub(r"[\s、。・！!？?]+", "", s)
            if key not in seen:
                seen.add(key)
                result.append({"summary": s, "at": item.get("at") or now_iso})

    for txt in new_texts:
        if isinstance(txt, str) and txt.strip():
            s = txt.strip()
            key = re.sub(r"[\s、。・！!？?]+", "", s)
            if key not in seen:
                seen.add(key)
                result.append({"summary": s, "at": now_iso})

    return result[-MAX_TOPIC_SUMMARIES:]


async def record_turn_and_maybe_update_db(
    room_id: str,
    user_id: str | None,
    display_name: str | None,
    user_text: str,
    reply_text: str,
    history_deque: deque,
) -> None:
    mem = await get_room_memory(room_id)
    now_iso = datetime.now(timezone.utc).isoformat()
    mem["last_user_message_at"] = now_iso
    mem["turns_since_update"] = int(mem.get("turns_since_update") or 0) + 1

    if user_id:
        users = mem.setdefault("users", {})
        udata = users.setdefault(user_id, {})
        if display_name and not udata.get("display_name"):
            udata["display_name"] = display_name

    # 5回会話したら1回DBアップデート
    if mem["turns_since_update"] >= MEMORY_BATCH_SIZE:
        try:
            recent_dialogue = [m["content"] for m in list(history_deque)[-15:]]
            recent_dialogue.append(f"チャッキー: {reply_text}")
            patch = await asyncio.to_thread(_extract_room_memory_update_sync, mem, recent_dialogue)

            aliases = set(mem.get("bot_aliases") or DEFAULT_ALIASES)
            for a in patch.get("bot_aliases_add") or []:
                if isinstance(a, str) and a.strip():
                    aliases.add(a.strip())
            mem["bot_aliases"] = list(aliases)

            if isinstance(patch.get("bot_profile"), str) and patch["bot_profile"].strip():
                mem["bot_profile"] = patch["bot_profile"].strip()[:500]

            users = mem.setdefault("users", {})
            for uid, u_patch in (patch.get("users_update") or {}).items():
                if not isinstance(u_patch, dict):
                    continue
                cur = users.setdefault(uid, {})
                for k in ("display_name", "call_name", "real_name", "age", "occupation", "relations", "topics"):
                    v = u_patch.get(k)
                    if isinstance(v, str) and v.strip():
                        cur[k] = v.strip()

            mem["topic_summaries"] = _dedupe_topic_summaries(
                mem.get("topic_summaries") or [],
                patch.get("new_topic_summaries") or [],
            )
            mem["turns_since_update"] = 0
            logger.info("Room memory updated (5-turn batch): room_id=%s", str(room_id)[:12])
        except Exception:
            logger.warning("5-turn room memory batch update failed", exc_info=True)

    room_memories_cache[room_id] = mem
    await asyncio.to_thread(_db_upsert_room_memory_sync, mem)


# =====================================
# 旬のニュース取得（RSS）＆自発発話ループ
# =====================================

def _fetch_latest_news_sync(limit: int = 5) -> list[str]:
    url = "https://news.google.com/rss?hl=ja&gl=JP&ceid=JP:ja"
    try:
        req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
        with urllib.request.urlopen(req, timeout=8) as resp:
            xml_data = resp.read()
        root = ET.fromstring(xml_data)
        titles = []
        for item in root.findall(".//item")[:limit]:
            title = item.findtext("title")
            if title:
                titles.append(title.strip())
        return titles
    except Exception:
        logger.warning("Failed to fetch RSS news", exc_info=True)
        return []


def _compute_next_proactive_slot(now_jst: datetime) -> datetime:
    # 1〜1時間30分後に次の枠を設定
    delta_minutes = random.randint(60, 90)
    candidate = now_jst + timedelta(minutes=delta_minutes)
    if candidate.hour >= 22:
        next_day = (now_jst + timedelta(days=1)).replace(hour=9, minute=random.randint(0, 30), second=0, microsecond=0)
        return next_day
    if candidate.hour < 9:
        return candidate.replace(hour=9, minute=random.randint(0, 30), second=0, microsecond=0)
    return candidate


def _generate_proactive_message_sync(mem: dict, news_titles: list[str], now_jst: datetime) -> str:
    client = genai.Client(api_key=GEMINI_API_KEY)
    topics = [t.get("summary", "") for t in (mem.get("topic_summaries") or [])[-15:] if isinstance(t, dict)]
    prompt = f"""
{build_system_prompt(mem, now_jst)}

あなたは今、ルームに自発的に話題を振ります。
以下のルールを守ってください：
- 過去の話題で補足・掘り下げできるものがあれば、それを優先して自然に話しかける。
- 該当する過去話題がなければ、以下の旬のニュース見出しから1つ選んで、19歳アイドルらしく感想や質問を交えて話題を振る。
- 押し付けがましくせず、100〜250文字程度で自然に。

過去の話題:
{chr(10).join(topics) if topics else "なし"}

旬のニュース見出し:
{chr(10).join(news_titles) if news_titles else "取得なし"}
""".strip()

    res = client.models.generate_content(
        model=GEMINI_MODEL,
        contents=prompt,
        config=types.GenerateContentConfig(
            max_output_tokens=500,
            response_mime_type="application/json",
        ),
    )
    data = json.loads(res.text or "{}")
    return sanitize_reply_text(data.get("reply") or "")


async def proactive_talk_worker() -> None:
    """9〜22時の1〜1.5時間枠でルームへ自発発話（24時間会話なしはスキップ）"""
    while True:
        await asyncio.sleep(600)  # 10分おきにチェック
        if not line_bot_api:
            continue

        now_utc = datetime.now(timezone.utc)
        now_jst = now_utc.astimezone(JST)
        if not (9 <= now_jst.hour < 22):
            continue

        room_ids = set(room_memories_cache.keys()) | {
            cid for cid in conversation_histories.keys() if str(cid).startswith(("C", "R"))
        }

        for room_id in room_ids:
            try:
                mem = await get_room_memory(room_id)
                last_msg_str = mem.get("last_user_message_at")
                if not last_msg_str:
                    continue
                last_msg_dt = datetime.fromisoformat(last_msg_str.replace("Z", "+00:00"))
                if (now_utc - last_msg_dt) >= timedelta(hours=24):
                    continue  # 24時間会話がない場合はプットしない

                next_slot_str = mem.get("next_proactive_at")
                if not next_slot_str:
                    mem["next_proactive_at"] = _compute_next_proactive_slot(now_jst).isoformat()
                    await asyncio.to_thread(_db_upsert_room_memory_sync, mem)
                    continue

                next_slot_dt = datetime.fromisoformat(next_slot_str)
                if now_jst < next_slot_dt:
                    continue

                news_titles = await asyncio.to_thread(_fetch_latest_news_sync, 5)
                msg = await asyncio.to_thread(_generate_proactive_message_sync, mem, news_titles, now_jst)
                if not msg:
                    continue

                await line_bot_api.push_message(room_id, TextSendMessage(text=msg))

                history = conversation_histories.setdefault(room_id, deque(maxlen=MAX_HISTORY))
                history.append({"role": "assistant", "content": msg})

                mem["last_proactive_at"] = now_jst.isoformat()
                mem["next_proactive_at"] = _compute_next_proactive_slot(now_jst).isoformat()
                room_memories_cache[room_id] = mem
                await asyncio.to_thread(_db_upsert_room_memory_sync, mem)
                logger.info("Proactive message sent to room_id=%s", str(room_id)[:12])
            except Exception:
                logger.warning("Proactive talk failed for room_id=%s", str(room_id)[:12], exc_info=True)


# =====================================
# ローカル返信候補判定
# =====================================

def is_reply_candidate(user_text, history, room_memory=None):
    if is_explicit_call(user_text, room_memory):
        return True
    if "佐川" in user_text or "千晶" in user_text:
        return True

    ai_patterns = [
        r"AI", r"ＡＩ", r"人工知能", r"ChatGPT", r"チャットGPT",
        r"ボット", r"bot", r"アイドル", r"歌詞", r"新曲", r"ライブ",
    ]
    if any(re.search(p, user_text, re.IGNORECASE) for p in ai_patterns):
        return True

    emotional_patterns = [
        r"バカ", r"馬鹿", r"アホ", r"ポンコツ", r"使えない", r"役立たず",
        r"頭悪い", r"黙って", r"偉そう", r"調子に乗", r"何様", r"所詮",
        r"どうせ", r"感情ない", r"人間じゃない", r"機械のくせに", r"AIのくせに",
        r"大したことない", r"相変わらず", r"さすが",
    ]
    if any(re.search(p, user_text, re.IGNORECASE) for p in emotional_patterns):
        recent_history = list(history)[-RECENT_ASSISTANT_WINDOW:]
        if any(m["role"] == "assistant" for m in recent_history):
            return True

    candidate_patterns = [
        r"[?？]", r"どう思う", r"どうかな", r"どうしたら", r"どうすれば",
        r"教えて", r"知ってる", r"わかる", r"分かる", r"できる", r"いいかな",
        r"いいと思う", r"かな？", r"誰か", r"何か", r"おすすめ", r"相談",
        r"聞きたい", r"意見", r"さっきの", r"この前の", r"ところで", r"ちなみに",
        r"どういうこと", r"どういう意味", r"これって", r"それって", r"呼んで", r"名前",
    ]
    if any(re.search(p, user_text) for p in candidate_patterns):
        return True

    recent_history = list(history)[-RECENT_ASSISTANT_WINDOW:]
    return any(m["role"] == "assistant" for m in recent_history)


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
                        parts=[types.Part.from_text(text="\n".join(pending_user_messages))],
                    )
                )
                pending_user_messages = []
            gemini_contents.append(
                types.Content(role="model", parts=[types.Part.from_text(text=content)])
            )
        else:
            pending_user_messages.append(content)

    if pending_user_messages:
        gemini_contents.append(
            types.Content(
                role="user",
                parts=[types.Part.from_text(text="\n".join(pending_user_messages))],
            )
        )

    while gemini_contents and gemini_contents[0].role == "model":
        gemini_contents.pop(0)

    return gemini_contents


# =====================================
# Gemini API呼び出し＆リトライ
# =====================================

def call_gemini_chat_api(conversation, room_memory):
    client = genai.Client(api_key=GEMINI_API_KEY)
    gemini_contents = convert_conversation(conversation)
    if not gemini_contents:
        return {"should_reply": False, "quote_reply": False, "reply": ""}

    response = client.models.generate_content(
        model=GEMINI_MODEL,
        contents=gemini_contents,
        config=types.GenerateContentConfig(
            system_instruction=build_system_prompt(room_memory),
            max_output_tokens=800,
            response_mime_type="application/json",
        ),
    )
    result = json.loads(response.text or "{}")
    should_reply = bool(result.get("should_reply", False))
    quote_reply = bool(result.get("quote_reply", False))
    reply = sanitize_reply_text(str(result.get("reply") or ""))
    return {"should_reply": should_reply, "quote_reply": quote_reply, "reply": reply}


def is_retryable_error(exc):
    code = getattr(exc, "code", None) or getattr(exc, "status_code", None)
    try:
        code = int(code)
    except (TypeError, ValueError):
        code = None
    if code in RETRYABLE_STATUS_CODES:
        return True
    return isinstance(exc, (asyncio.TimeoutError, TimeoutError, ConnectionError, aiohttp.ClientError))


async def call_gemini_with_retry(conversation, room_memory):
    for attempt in range(len(RETRY_DELAYS) + 1):
        try:
            return await asyncio.to_thread(call_gemini_chat_api, conversation, room_memory)
        except Exception as exc:
            if not is_retryable_error(exc) or attempt >= len(RETRY_DELAYS):
                raise
            await asyncio.sleep(RETRY_DELAYS[attempt])
    raise RuntimeError("Gemini retry ended unexpectedly")


# =====================================
# LINE設定・初期化
# =====================================

channel_secret = os.getenv("ChannelSecret")
channel_access_token = os.getenv("ChannelAccessToken")
if not channel_secret or not channel_access_token:
    logger.error("ChannelSecret or ChannelAccessToken is not configured")
    sys.exit(1)

app = FastAPI()
session = None
line_bot_api = None
proactive_task = None
parser = WebhookParser(channel_secret)


@app.on_event("startup")
async def startup():
    global session, line_bot_api, proactive_task
    session = aiohttp.ClientSession()
    line_bot_api = AsyncLineBotApi(channel_access_token, AiohttpAsyncHttpClient(session))
    proactive_task = asyncio.create_task(proactive_talk_worker())
    logger.info("Chakkie Bot started")


@app.on_event("shutdown")
async def shutdown():
    global session, proactive_task
    if proactive_task:
        proactive_task.cancel()
    if session and not session.closed:
        await session.close()
    logger.info("Chakkie Bot stopped")


async def send_line_reply(reply_token: str, text: str, quote_token: str | None = None, use_quote: bool = False):
    if use_quote and quote_token and session and not session.closed:
        url = "https://api.line.me/v2/bot/message/reply"
        headers = {"Authorization": f"Bearer {channel_access_token}", "Content-Type": "application/json"}
        payload = {
            "replyToken": reply_token,
            "messages": [{"type": "text", "text": text, "quoteToken": quote_token}],
        }
        async with session.post(url, headers=headers, json=payload) as resp:
            if resp.status == 200:
                return True
    await line_bot_api.reply_message(reply_token, TextSendMessage(text=text))
    return False


async def get_user_display_name(chat_id, group_id, room_id, user_id):
    if not user_id:
        return None
    cache_key = (chat_id, user_id)
    if cache_key in user_name_cache:
        return user_name_cache[cache_key]
    try:
        if group_id:
            profile = await line_bot_api.get_group_member_profile(group_id, user_id)
        elif room_id:
            profile = await line_bot_api.get_room_member_profile(room_id, user_id)
        else:
            profile = await line_bot_api.get_profile(user_id)
        name = (getattr(profile, "display_name", None) or "").strip()
        if name:
            user_name_cache[cache_key] = name
            return name
    except Exception:
        logger.warning("Could not retrieve user profile: user_id=%s", str(user_id)[-6:], exc_info=True)
    return None


@app.get("/")
async def root():
    return {"message": "Hello from Chakkie Bot!"}


@app.post("/callback")
async def handle_callback(request: Request):
    body = await request.body()
    body_text = body.decode("utf-8")
    signature = request.headers.get("X-Line-Signature", "")

    try:
        events = parser.parse(body_text, signature)
    except InvalidSignatureError:
        raise HTTPException(status_code=400, detail="Invalid signature")

    for event in events:
        if not isinstance(event, MessageEvent) or not isinstance(event.message, TextMessage):
            continue

        message_id = getattr(event.message, "id", None)
        if message_id:
            if message_id in processed_message_ids:
                continue
            processed_message_ids.append(message_id)

        user_text = event.message.text.strip()
        if not user_text:
            continue

        quote_token = getattr(event.message, "quote_token", None)
        source = event.source
        group_id = getattr(source, "group_id", None)
        room_id = getattr(source, "room_id", None)
        user_id = getattr(source, "user_id", None)
        chat_id = group_id or room_id or user_id
        if not chat_id:
            continue

        history = conversation_histories.setdefault(chat_id, deque(maxlen=MAX_HISTORY))
        room_memory = await get_room_memory(chat_id)

        speaker_id = str(user_id or "unknown")[-6:]
        display_name = await get_user_display_name(chat_id, group_id, room_id, user_id)
        saved_user = (room_memory.get("users") or {}).get(user_id or "", {})
        effective_name = saved_user.get("call_name") or display_name
        speaker_label = f"参加者({effective_name} / ID:{speaker_id})" if effective_name else f"参加者(ID:{speaker_id})"

        previous_history = list(history)
        history.append({"role": "user", "content": f"{speaker_label}: {user_text}"})

        if not is_reply_candidate(user_text, previous_history, room_memory):
            continue

        explicit_call = is_explicit_call(user_text, room_memory)

        try:
            result = await call_gemini_with_retry(list(history), room_memory)
            if not result["should_reply"] and not explicit_call:
                continue
            reply_text = result["reply"]
            quote_reply = result["quote_reply"]
            if not reply_text:
                continue
        except Exception:
            logger.exception("Gemini response generation failed")
            continue

        current_turn = chat_turn_counter.get(chat_id, 0) + 1
        chat_turn_counter[chat_id] = current_turn
        last_wishlist_turn = wishlist_last_sent_turn.get(chat_id, -9999)
        if AMAZON_WISHLIST_URL in reply_text:
            if (current_turn - last_wishlist_turn) < WISHLIST_COOLDOWN_TURNS:
                reply_text = reply_text.replace(AMAZON_WISHLIST_URL, "").strip()
            else:
                wishlist_last_sent_turn[chat_id] = current_turn

        try:
            sent_quoted = await send_line_reply(event.reply_token, reply_text, quote_token, quote_reply)
            history.append({"role": "assistant", "content": reply_text})
            await record_turn_and_maybe_update_db(chat_id, user_id, display_name, user_text, reply_text, history)
            logger.info("Reply sent (quoted=%s)", sent_quoted)
        except Exception:
            logger.exception("LINE reply failed")

    return "OK"
