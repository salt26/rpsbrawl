from typing import List, Union, Dict, Tuple
from datetime import datetime, timedelta
from fastapi import Depends, FastAPI, HTTPException, WebSocket, WebSocketDisconnect, WebSocketException, status, Request
from fastapi.security import OAuth2PasswordBearer, OAuth2PasswordRequestForm
from fastapi.middleware.cors import CORSMiddleware
from sqlalchemy.orm import Session
from pytz import timezone
from jose import JWTError, jwt
from passlib.context import CryptContext

import threading
import queue
from collections import deque
import asyncio
import json
import traceback
import random
import os
import re
import time
import unicodedata

from . import crud, models, schemas
from .database import SessionLocal, engine

models.Base.metadata.create_all(bind=engine)

# 옛 형식의 봇 이름을 새 형식으로 바꿈
with SessionLocal() as _db:
    _renamed = crud.rename_old_bots(_db)
    if _renamed:
        print(f"renamed {_renamed} bots to the new name format", flush=True)

MIN_HAND_INTERVAL = 0.8 # 같은 사람이 받아들여진 손을 낸 뒤 다음 손을 낼 수 있기까지의 최소 시간(초)

# 사용자 이름 검사
NAME_MAX_LENGTH = 32
# 주소·쿼리·HTML 등에서 다르게 해석될 수 있는 글자
NAME_FORBIDDEN_CHARS = set("&#%+?=/\\'\"`<>;")
# 제어 문자, 보이지 않는 서식 문자, 사용자 정의 문자, 줄·문단 구분자
NAME_FORBIDDEN_CATEGORIES = {"Cc", "Cf", "Co", "Cs", "Zl", "Zp"}
# 이름 맨 앞에 올 수 없는 글자(결과 .csv를 엑셀에서 열 때 수식으로 해석되는 것을 막는다). 중간에는 써도 된다.
NAME_FORBIDDEN_FIRST_CHARS = set("-@")
# 봇 이름 형식(새 형식 "S-0001-bot", 옛 형식 "S-1676609745-962277"). 대소문자, 숫자 길이와 관계없이 막는다.
NAME_BOT_RE = re.compile(r'^[SD]-[0-9]+-(bot|[0-9]+)$', re.IGNORECASE)

def check_name(name: str):
    # 사용할 수 없는 이름이면 오류 메시지를, 사용할 수 있으면 None을 반환
    if name is None or name.strip() == "":
        return "Name is required."
    if len(name) > NAME_MAX_LENGTH:
        return "Name must be no more than 32 characters long."
    if name != name.strip():
        return "Name cannot start or end with a space."
    for ch in name:
        if ch in NAME_FORBIDDEN_CHARS or unicodedata.category(ch) in NAME_FORBIDDEN_CATEGORIES:
            return "Name contains characters that cannot be used."
    if name[0] in NAME_FORBIDDEN_FIRST_CHARS:
        return "Name cannot start with - or @."
    if NAME_BOT_RE.match(name):
        return "This name cannot be used."
    return None

try:
    SECRET_KEY = os.environ["RPS_SECRET"]
except:
    SECRET_KEY = ""
ALGORITHM = "HS256"
ACCESS_TOKEN_EXPIRE_MINUTES = 2 # 토큰은 받자마자 웹소켓 접속에 한 번 쓰므로 짧게 둔다

pwd_context = CryptContext(schemes=["bcrypt"], deprecated="auto")
valid_tokens = []

app = FastAPI()
oauth2_scheme = OAuth2PasswordBearer(tokenUrl="token")

origins = [
    "http://localhost:3000" # TODO 포트 번호 바꾸기
]

app.add_middleware(
    CORSMiddleware,
    allow_origins=origins,
    allow_credentials=True, # OAuth 사용 시 True로 바꾸기
    allow_methods=["*"],
    allow_headers=["*"],
)

JSON_SENDING_MODE = "text"
JSON_RECEIVING_MODE = "text"

# Dependency
def get_db():
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()

def verify_password(plain_password, hashed_password):
    return pwd_context.verify(plain_password, hashed_password)

def get_password_hash(password):
    return pwd_context.hash(password)

def get_auth(username):
    try:
        with open('sql_app/auths.json') as f:
            auths = json.load(f)
    except:
        auths = []
    return next((x for x in auths if x["username"] == username), None)

def authenticate(username: str, password: str):
    auth = get_auth(username)
    if not auth:
        return False
    if not verify_password(password, auth["hashed_password"]):
        return False
    return auth

def create_access_token(data: dict, expires_delta: timedelta | None = None):
    to_encode = data.copy()
    if expires_delta:
        expire = datetime.utcnow() + expires_delta
    else:
        expire = datetime.utcnow() + timedelta(minutes=15)
    to_encode.update({"exp": expire})
    encoded_jwt = jwt.encode(to_encode, SECRET_KEY, algorithm=ALGORITHM)
    return encoded_jwt

def get_current_auth(token: str, credentials_exception: Exception, ip: str):
    if token not in valid_tokens:
        # 토큰은 1회용 - 재사용 방지
        print("소멸한 토큰 사용")
        raise credentials_exception
    try:
        payload = jwt.decode(token, SECRET_KEY, algorithms=[ALGORITHM])
        username: str = payload.get("sub")
        if username is None:
            raise credentials_exception
        source_ip: str = payload.get("source_ip")
        exp: int = payload.get("exp")
        token_data = schemas.TokenDataBase(username=username, source_ip=source_ip)
    except JWTError:
        print("잘못된 토큰")
        raise credentials_exception
    auth = get_auth(username=token_data.username)
    if auth is None:
        # 등록되지 않은 사용자 이름일 경우
        print("등록되지 않은 사용자")
        raise credentials_exception
    if source_ip is None or source_ip != ip:
        # 토큰을 생성할 때의 클라이언트 IP가 현재 요청을 보낸 IP와 일치하지 않는 경우
        # 모바일 통신망(통신사 NAT)에서는 연결마다 공인 IP가 바뀔 수 있어서, 거절하면 모바일에서 입장이 안 된다. 기록만 남긴다.
        print("IP 불일치(허용)")
    if exp is None or exp < datetime.utcnow().timestamp():
        # 기한이 만료된 토큰인 경우
        print("기한 만료")
        raise credentials_exception
    try:
        # 토큰 소멸
        valid_tokens.remove(token)
    except ValueError:
        pass
    return auth

async def get_current_auth_http(request: Request, token: str = Depends(oauth2_scheme)):
    credentials_exception = HTTPException(
        status_code=status.HTTP_401_UNAUTHORIZED,
        detail="Could not validate credentials",
        headers={"WWW-Authenticate": "Bearer"},
    )
    return get_current_auth(token, credentials_exception, request.headers.get("X-Forwarded-For", request.client.host))

async def get_current_auth_websocket(websocket: WebSocket, token: str = Depends(oauth2_scheme)):
    credentials_exception = WebSocketException(
        code=status.WS_1008_POLICY_VIOLATION,
        reason="Could not validate credentials"
    )
    return get_current_auth(token, credentials_exception, websocket.headers.get("X-Forwarded-For", websocket.client.host))

@app.post("/token", response_model=schemas.TokenBase)
async def login_for_access_token(
    request: Request,
    form_data: OAuth2PasswordRequestForm = Depends()
):
    auth = authenticate(form_data.username, form_data.password)
    if not auth:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Incorrect username or password",
            headers={"WWW-Authenticate": "Bearer"},
        )
    client_ip = request.headers.get("X-Forwarded-For", request.client.host)
    access_token_expires = timedelta(minutes=ACCESS_TOKEN_EXPIRE_MINUTES)
    access_token = create_access_token(
        data={"sub": auth["username"], "source_ip": client_ip}, expires_delta=access_token_expires
    )
    valid_tokens.append(access_token)
    return {"access_token": access_token, "token_type": "bearer"}

# 웹소켓이 속한 이벤트 루프가 멈췄을 때 무한정 기다리지 않도록 하는 제한 시간 (초)
SENDING_TIMEOUT = 20

async def run_in_loop(coroutine, loop: asyncio.AbstractEventLoop):
    # 웹소켓은 연결을 맺은 이벤트 루프(메인 스레드)에서만 안전하게 사용할 수 있으므로,
    # 게임 스레드나 주기 관리 스레드에서 메시지를 보낼 때에는 그 루프에 작업을 맡기고 끝나기를 기다린다.
    # 같은 루프에서 호출하더라도 같은 대기열을 거치게 하여, 나중에 만든 메시지가 먼저 전송되는 일을 줄인다.
    try:
        future = asyncio.run_coroutine_threadsafe(coroutine, loop)
    except RuntimeError:
        # 이미 닫힌 이벤트 루프
        coroutine.close()
        raise
    return await asyncio.wait_for(asyncio.wrap_future(future), SENDING_TIMEOUT)

class ConnectionManager:
    def __init__(self):
        # List[WebSocket, int, int, AbstractEventLoop, str]: [연결된 웹소켓 클래스, person_id, room_id, 웹소켓이 속한 이벤트 루프, 재접속 키]
        # 방에 입장하지 않은 사람은 room_id = -1
        # 재접속 키: 브라우저 탭마다 만드는 임의의 문자열. 같은 탭에서 다시 접속할 때 이전 연결을 대신하는 데 쓴다. (없으면 "")
        self.active_connections: List[List[Union[WebSocket, int, asyncio.AbstractEventLoop]]] = []
        self._closing_tasks = set()  # 백그라운드로 닫는 중인 이전 연결 (작업이 중간에 사라지지 않게 참조를 잡아 둠)

    def find_connection_by_websocket(self, websocket: WebSocket):
        return next((x for x in self.active_connections if x[0] == websocket), None)

    def find_connection_by_person_id(self, person_id: int):
        return next((x for x in self.active_connections if x[1] == person_id), None)

    def find_all_connections_by_room_id(self, room_id: int):
        return list(filter(lambda x: x[2] == room_id, self.active_connections))

    def change_room_id(self, person_id: int, new_room_id: int):
        connection = self.find_connection_by_person_id(person_id)
        connection[2] = new_room_id

    def get_room_id(self, person_id: int):
        connection = self.find_connection_by_person_id(person_id)
        return connection[2]

    async def connect(self, websocket: WebSocket, person_id: int, room_id: int = -1, key: str = ""):
        await websocket.accept()
        self.active_connections.append([websocket, person_id, room_id, asyncio.get_running_loop(), key])

    def disconnect(self, websocket: WebSocket):
        self.active_connections = list(filter(lambda x: x[0] != websocket, self.active_connections))

    async def close(self, websocket: WebSocket):
        await websocket.close()
        self.disconnect(websocket=websocket)

    async def close_with_person_id(self, person_id: int):
        connection = self.find_connection_by_person_id(person_id)
        if connection:
            # 목록에서 먼저 빼서, 닫히는 연결의 정리 코드가 이 사람을 방에서 내보내지 않게 함
            try:
                self.active_connections.remove(connection)
            except:
                pass
            # 네트워크가 끊긴 연결이면 닫기가 10초 넘게 걸리고(websockets 라이브러리가 취소도 무시함) 그동안 새 연결을 받지 못하므로,
            # 닫기는 백그라운드로 맡기고 기다리지 않는다.
            task = asyncio.ensure_future(self._close_quietly(connection[0]))
            self._closing_tasks.add(task)
            task.add_done_callback(self._closing_tasks.discard)

    async def _close_quietly(self, websocket: WebSocket):
        try:
            await websocket.close()
        except Exception:
            pass

    async def send_text(request: str, response: str, message: str, websocket: WebSocket):
        obj = {}
        obj["request"] = request
        obj["response"] = response
        obj["type"] = "message"
        obj["message"] = message
        await websocket.send_json(obj, mode=JSON_SENDING_MODE)

    async def send_json(request: str, response: str, type: str, data: dict or list, websocket: WebSocket):
        obj = {}
        obj["request"] = request
        obj["response"] = response
        obj["type"] = type
        obj["data"] = data
        await websocket.send_json(obj, mode=JSON_SENDING_MODE)

    async def broadcast_json(self, request: str, type: str, data: dict or list, room_id: int):
        # 한 방 전체의 사람들에게 공통된 JSON을 보냄
        obj = {}
        obj["request"] = request
        obj["response"] = "broadcast"
        obj["type"] = type
        obj["data"] = data
        await self.send_to_room(obj, room_id)

    async def broadcast_text(self, request: str, message: str, room_id: int):
        # 한 방 전체의 사람들에게 공통된 JSON을 보냄
        obj = {}
        obj["request"] = request
        obj["response"] = "broadcast"
        obj["type"] = "message"
        obj["message"] = message
        await self.send_to_room(obj, room_id)

    async def send_to_room(self, obj: dict, room_id: int):
        # JSON 문자열은 한 번만 만들어 한 방 전체의 사람들에게 똑같이 보냄
        text = json.dumps(obj)
        websockets_by_loop = {}
        for connection in self.find_all_connections_by_room_id(room_id):
            websockets_by_loop.setdefault(connection[3], []).append(connection[0])
        for loop, websockets in websockets_by_loop.items():
            try:
                await run_in_loop(ConnectionManager.send_to_websockets(text, websockets), loop)
            except Exception:
                traceback.print_exc()

    async def send_to_websockets(text: str, websockets: List[WebSocket]):
        # 동시에 보내서, 전송이 느리거나 실패한 사람이 있더라도 다른 사람에게 영향을 주지 않게 함
        async def send(websocket: WebSocket):
            try:
                if JSON_SENDING_MODE == "text":
                    await websocket.send_text(text)
                else:
                    await websocket.send_bytes(text.encode("utf-8"))
            except Exception:
                traceback.print_exc()
        await asyncio.gather(*[send(websocket) for websocket in websockets])

class BotManager:
    def __init__(self) -> None:
        # List[int, int]: [bot_id, room_id]
        # 플레이 중인 방에서 현재 돌아가고 있는 봇만 이 목록에 표시된다.
        self.active_bots: List[List[int]] = []
        # 여러 방이 동시에 시작할 때 같은 봇을 두 방에 주거나 같은 번호의 봇을 두 번 만들지 않도록 함
        self.lock = threading.Lock()

    def get_skilled_bot(self, room_id: int, db: Session = Depends(get_db)):
        # Person 중 is_human이 False이고 이름이 "S-"로 시작하는 봇들을 모두 찾는다.
        # 그 중 현재 active_bots에 있는 봇들은 거른다.
        # 남는 봇이 있으면 반환한다.
        # 남는 봇이 없으면 새로 만들어 반환한다.
        with self.lock:
            bots = crud.get_bots(db, "S")
            remaining_bots = list(set(map(lambda b: b.id, bots)).difference(set(map(lambda b: b[0], self.active_bots))))
            if len(remaining_bots) > 0:
                self.active_bots.append([remaining_bots[0], room_id])
                return crud.get_person(db, remaining_bots[0])
            else:
                bot = crud.create_bot(db, "S")
                # 새 봇의 이름 예: "S-0001-bot"
                self.active_bots.append([bot.id, room_id])
                return bot

    def get_dumb_bot(self, room_id: int, db: Session = Depends(get_db)):
        # Person 중 is_human이 False이고 이름이 "D-"로 시작하는 봇들을 모두 찾는다.
        # 그 중 현재 active_bots에 있는 봇들은 거른다.
        # 남는 봇이 있으면 반환한다.
        # 남는 봇이 없으면 새로 만들어 반환한다.
        with self.lock:
            bots = crud.get_bots(db, "D")
            remaining_bots = list(set(map(lambda b: b.id, bots)).difference(set(map(lambda b: b[0], self.active_bots))))
            if len(remaining_bots) > 0:
                self.active_bots.append([remaining_bots[0], room_id])
                return crud.get_person(db, remaining_bots[0])
            else:
                bot = crud.create_bot(db, "D")
                # 새 봇의 이름 예: "D-0001-bot"
                self.active_bots.append([bot.id, room_id])
                return bot

    def release_bot(self, bot_id: int):
        with self.lock:
            self.active_bots = list(filter(lambda b: b[0] != bot_id, self.active_bots))

SEOUL = timezone('Asia/Seoul')

def format_hand_time(t: datetime):
    return t.astimezone(SEOUL).strftime("%Y-%m-%d %H:%M:%S.%f %Z")

class HandWriter:
    # 받아들인 손을 대기열에 모았다가 DB 쓰기 전용 스레드에서 한 번의 커밋으로 저장한다.
    # 손을 낸 사람과 방 전체에 보내는 응답은 DB 저장을 기다리지 않는다.
    BATCH_INTERVAL = 0.1    # 첫 손이 들어온 뒤 이만큼(초) 더 모았다가 저장

    def __init__(self) -> None:
        self.queue: "queue.Queue[tuple]" = queue.Queue()
        threading.Thread(target=self.run, daemon=True).start()

    def put(self, room_id: int, person_id: int, hand: int, time: datetime, score: int):
        self.queue.put((room_id, person_id, hand, time, score))

    def flush(self):
        # 지금까지 넣은 손이 모두 저장될 때까지 기다림 (게임 종료 시 결과를 DB에서 읽기 전에 호출)
        self.queue.join()

    def run(self):
        db = SessionLocal()
        while True:
            items = [self.queue.get()]
            time.sleep(self.BATCH_INTERVAL)
            while True:
                try:
                    items.append(self.queue.get_nowait())
                except queue.Empty:
                    break
            try:
                crud.save_hands(db, items)
            except Exception:
                traceback.print_exc()
                db.rollback()
                # 한 번에 저장하지 못하면 하나씩 저장해서, 문제가 있는 손 하나 때문에 나머지를 잃지 않게 함
                for item in items:
                    try:
                        crud.save_hands(db, [item])
                    except Exception:
                        traceback.print_exc()
                        db.rollback()
            finally:
                for _ in items:
                    self.queue.task_done()

class HandManager:
    # 플레이 중인 방의 상태를 메모리에 들고 있어서, 손을 처리할 때 DB를 읽거나 기다리지 않는다.
    # 사람의 손(메인 스레드)과 봇의 손(방마다 있는 게임 스레드)이 함께 쓰므로 반드시 self.lock 안에서 읽고 쓴다.
    def __init__(self) -> None:
        self.lock = threading.Lock()
        # self.rooms[room_id] = {
        #   "mode": RoomModeEnum, "started": bool, "ended": bool,
        #   "last_room_hand": 방 전체의 마지막 손 int (없으면 None),
        #   "recent": 최근 손 6개 (방송용 dict, read_hands()와 같은 형식),
        #   "persons": {person_id: read_game()의 한 항목과 같은 정보(rank 제외)},
        #   "last": {person_id: (마지막 손 int(낸 적이 없으면 -1), 그 손으로 바뀐 점수(낸 적이 없으면 0))},
        #   "last_time": {person_id: 마지막으로 받아들여진 손의 시각(time.monotonic())} }
        self.rooms: Dict[int, dict] = {}

    def initialize_for_room(self, room_id: int, db: Session):
        # 방에서 게임이 시작될 때(봇 입장 후) 호출해주어야 함. DB에서 한 번 읽어 채운다.
        room = crud.get_room(db, room_id)
        if room is None:
            return
        games = crud.get_games_with_person(db, room_id=room_id)
        recent = crud.get_hands_with_person(db, room_id=room_id, limit=6)
        state = {
            "mode": room.mode,
            "started": room.start_time is not None,
            "ended": room.end_time is not None,
            "last_room_hand": int(recent[-1].hand) if len(recent) > 0 else None,
            "recent": deque(format_hands(recent), maxlen=6),
            "persons": {g.person_id: {
                'team': g.team,
                'name': g.name,
                'is_host': g.is_host,
                'is_human': g.is_human,
                'score': g.score,
                'win': g.win,
                'draw': g.draw,
                'lose': g.lose,
                'room_id': g.room_id,
            } for g in games},
            "last": {g.person_id: (-1, 0) for g in games},
            "last_time": {},
        }
        with self.lock:
            self.rooms[room_id] = state

    def mark_started(self, room_id: int):
        # 손 입력을 받기 시작할 때 호출
        with self.lock:
            if room_id in self.rooms:
                self.rooms[room_id]["started"] = True

    def mark_ended(self, room_id: int):
        # 손 입력을 그만 받을 때 호출. 이후의 손은 "Game has ended."로 거절된다.
        with self.lock:
            if room_id in self.rooms:
                self.rooms[room_id]["ended"] = True

    def get_status(self, room_id: int):
        # 봇이 사용. 방이 없거나 끝났으면 None, 아니면 (손 입력을 받는 중인지, 방 모드, 방 전체의 마지막 손) 반환
        with self.lock:
            s = self.rooms.get(room_id)
            if s is None or s["ended"]:
                return None
            return (s["started"], s["mode"], s["last_room_hand"])

    def get_last_hand(self, room_id: int, person_id: int):
        with self.lock:
            s = self.rooms.get(room_id)
            if s is None or person_id not in s["last"]:
                return -1
            return s["last"][person_id][0]

    def play_hand(self, room_id: int, person_id: int, hand: int, min_interval: float = 0):
        # 손 하나를 검사하고 받아들인다. (방송할 hand_data, 오류 코드) 반환
        # 오류 코드는 crud.create_hand()와 같다. 추가로 -1: 메모리에 방이 없음, 8: 너무 빠름(min_interval 이내)
        with self.lock:
            s = self.rooms.get(room_id)
            if s is None:
                return (None, -1)
            if min_interval > 0:
                t = s["last_time"].get(person_id)
                if t is not None and time.monotonic() - t < min_interval:
                    return (None, 8)
            if not s["started"]:
                return (None, 2)
            if s["ended"]:
                return (None, 6)
            if person_id not in s["persons"]:
                return (None, 3)
            if s["last_room_hand"] is None:
                return (None, 4)
            if s["mode"] == schemas.RoomModeEnum.Limited and s["last"][person_id][0] == hand:
                return (None, 7)

            now = datetime.now()
            score = crud.hand_score(hand, s["last_room_hand"])
            p = s["persons"][person_id]
            p["score"] += score
            if score == 1:
                p["win"] += 1
            elif score == 0:
                p["draw"] += 1
            else:
                p["lose"] += 1
            s["last"][person_id] = (hand, score)
            s["last_time"][person_id] = time.monotonic()
            s["last_room_hand"] = hand
            s["recent"].append({
                'team': p["team"],
                'name': p["name"],
                'is_human': p["is_human"],
                'hand': hand,
                'score': score,
                'time': format_hand_time(now),
                'room_id': room_id,
            })
            # 잠금 안에서 넣으므로 DB에도 받아들인 순서대로 저장된다.
            hand_writer.put(room_id, person_id, hand, now, score)

            # read_game()과 같은 순서: 점수, 이긴 횟수, 비긴 횟수가 많은 순 (같으면 person_id 순)
            ranked = sorted(s["persons"].values(), key=lambda e: (e["score"], e["win"], e["draw"]), reverse=True)
            game_list = [{
                'rank': index + 1,
                'team': g["team"],
                'name': g["name"],
                'is_host': g["is_host"],
                'is_human': g["is_human"],
                'score': g["score"],
                'win': g["win"],
                'draw': g["draw"],
                'lose': g["lose"],
                'room_id': g["room_id"],
            } for index, g in enumerate(ranked)]
            hand_data = {
                "hand_list": list(s["recent"]),
                "game_list": game_list,
                "last_hand": dict(s["last"]),
                "hand_person_id": person_id
            }
            return (hand_data, 0)

    def end_for_room(self, room_id: int):
        # 방에서 게임이 종료될 때 데이터 삭제
        with self.lock:
            self.rooms.pop(room_id, None)

cManager = ConnectionManager()
bManager = BotManager()
hand_writer = HandWriter()
hManager = HandManager()
#lock = threading.Lock()
room_list_dirty_bit = threading.Event()
room_list_dirty_bit.clear()
event_loop_for_main = asyncio.get_event_loop()
event_loop_for_periodic_manager = asyncio.new_event_loop()

@app.websocket("/signin")
async def websocket_endpoint(websocket: WebSocket, name: str, token: str, key: str = "", db: Session = Depends(get_db)):
    await get_current_auth_websocket(websocket, token)

    name_error = check_name(name)
    if name_error is not None:
        await websocket.accept()
        await ConnectionManager.send_text("signin", "error", name_error, websocket)
        await websocket.close()
        return
    
    person = crud.get_person_by_name(db, name=name)
    if person is None:
        person = crud.create_person(db, name=name)

    
    key = key[:64]
    connection = cManager.find_connection_by_person_id(person.id)
    if connection:
        # 같은 브라우저 탭에서 다시 접속하는 경우(새로고침, 네트워크 끊김 후 재접속): 서버가 아직 끊김을 모르는 이전 연결을 대신한다.
        same_client = key != "" and connection[4] == key
        old_room_id = connection[2]

        # 같은 이름의 사람이 현재 접속 중이고 그 사람이 대기 방 또는 플레이 중인 방에 있는 경우에는 (같은 탭이 아니면) 로그인할 수 없음
        if old_room_id != -1 and not same_client:
            await websocket.accept()
            await ConnectionManager.send_text("signin", "error", "The same person has already entered in non-end room.", websocket)
            await websocket.close()
            return

        # 같은 이름으로 중복 접속하는 경우, 기존의 사람이 방 목록 화면에 있었다면 그 사람을 강제로 로그아웃시킴
        await cManager.close_with_person_id(person.id)

        if old_room_id != -1:
            # 이전 연결이 끊긴 것처럼 처리: 대기 방에 있었다면 퇴장시킴 (플레이 중인 방은 아래에서 재접속 처리)
            room, error_code = crud.update_room_to_quit(db, old_room_id, person.id)
            if error_code == 0 and room is not None:
                await cManager.broadcast_json("disconnected", "game_list", read_game(old_room_id, db), old_room_id)
            room_list_dirty_bit.set()

    # 웹소켓 연결 시작
    await cManager.connect(websocket, person.id, key=key)
    try:
        # 재접속(Play 중인 방에서 연결이 끊겼다가 다시 접속하는 경우)인지 확인
        # 이때 방 garbage collection(종료 시간이 넘었는데 여전히 Play 상태인 방들을 End 상태로 변경)도 일어남
        (recon_room_id, is_hand_allowed) = crud.check_person_playing(db, person.id)
        if recon_room_id == -1:
            profile_and_room_list = {
                'name': person.name,
                'person_id': person.id,
                'rooms': read_non_end_rooms(db)
            }
            # 개인에게 프로필과 방 목록이 포함된 정보 응답
            await ConnectionManager.send_json("signin", "success", "profile_and_room_list", profile_and_room_list, websocket)

        elif is_hand_allowed:
            # 재접속 시도 (손 입력을 받는 중이거나 손 입력 받기 전의 방)
            cManager.change_room_id(person.id, recon_room_id)
            recon_data = {
                'name': person.name,
                'person_id': person.id,
                'room': read_room(recon_room_id, db),
                'hand_list': read_hands(recon_room_id, 6, db),
                'game_list': read_game(recon_room_id, db)
            }
            asyncio.set_event_loop(event_loop_for_main)

            # https://github.com/python/cpython/issues/95474

            #event_loop_for_main.run_forever()
            await ConnectionManager.send_json("signin", 'reconnected_game', "recon_data", recon_data, websocket)

        else:
            # 재접속 시도 (결과 창으로 넘어간 방)
            cManager.change_room_id(person.id, recon_room_id)
            recon_data = {
                'name': person.name,
                'person_id': person.id,
                'room': read_room(recon_room_id, db),
                'hand_list': read_all_hands(recon_room_id, db),
                'game_list': read_game(recon_room_id, db)
            }
            asyncio.set_event_loop(event_loop_for_main)
            await ConnectionManager.send_json("signin", 'reconnected_result', "recon_data", recon_data, websocket)

        # 무한 루프를 돌면서 클라이언트에게 요청을 받고 처리하고 응답
        await after_signin(websocket, person.id, db)

    except WebSocketDisconnect:
        #print("연결 끊어짐")
        connection = cManager.find_connection_by_websocket(websocket)
        if connection is None:
            # 같은 탭의 새 연결로 대체되어 이미 목록에서 빠진 연결: 방에서 내보내지 않음
            return
        room_id = connection[2]
        cManager.disconnect(websocket)

        # 접속이 끊긴 사람이 대기 방에 있었다면 자동으로 퇴장시킴
        room, error_code = crud.update_room_to_quit(db, room_id, person.id)

        if error_code == 0 and room is not None:
            await cManager.broadcast_json("disconnected", "game_list", read_game(room_id, db), room_id) # disconnect`ed`
        room_list_dirty_bit.set()
    except Exception:
        #print("다른 예외")
        traceback.print_exc()
        connection = cManager.find_connection_by_websocket(websocket)
        if connection is None:
            # 같은 탭의 새 연결로 대체되어 이미 목록에서 빠진 연결: 방에서 내보내지 않음
            return
        room_id = connection[2]
        if websocket.state == 1:
            # CONNECTED
            #print("CONNECTED -> close()")
            await cManager.close(websocket)
        else:
            # DISCONNECTED or CONNECTING
            #print("DISCONNECTED or CONNECTING -> disconnect()")
            cManager.disconnect(websocket)

        # 접속이 끊긴 사람이 대기 방에 있었다면 자동으로 퇴장시킴
        #print("update_room_to_quit")
        room, error_code = crud.update_room_to_quit(db, room_id, person.id)

        if error_code == 0 and room is not None:
            #print("접속 끊긴 사람 퇴장 완료")
            #print("broadcast_json disconnect game_list")
            await cManager.broadcast_json("disconnect", "game_list", read_game(room_id, db), room_id)   # disconnect
        #print("dirty_bit set")
        room_list_dirty_bit.set()
    

@app.get("/")
def read_root():
    # (디버깅 용도)
    return {"Hello": "World"}

@app.get("/connections")
def read_connections(current_auth: schemas.AuthBase = Depends(get_current_auth_http)):
    # (디버깅 용도)
    ret = []
    for con in cManager.active_connections:
        ret.append({'room_id': con[2], 'person_id': con[1]})
    return {"connections": ret}

"""
@app.get("/room/list", response_model=List[schemas.Room])
def read_all_room(db: Session = Depends(get_db)):
    # 모든 방 목록 반환 (디버깅 용도)
    rooms = crud.get_rooms(db)
    return rooms
    # 최종 배포 시에는 반드시 이 함수를 지워야 함!
"""

def read_room(room_id: int, db: Session = Depends(get_db)):
    # 해당 방 반환
    db_room = crud.get_room(db, room_id)
    if db_room is None:
        return None
        #raise HTTPException(status_code=404, detail="Room not found")
    
    to = -1
    td = -1
    it = ""
    st = ""
    et = ""
    np = len(db_room.persons)
    if db_room.time_offset is not None:
        to = db_room.time_offset
    if db_room.time_duration is not None:
        td = db_room.time_duration
    if db_room.init_time is not None:
        it = db_room.init_time.astimezone(timezone('Asia/Seoul')).strftime("%Y-%m-%d %H:%M:%S.%f %Z")
    if db_room.start_time is not None:
        st = db_room.start_time.astimezone(timezone('Asia/Seoul')).strftime("%Y-%m-%d %H:%M:%S.%f %Z")
    if db_room.end_time is not None:
        et = db_room.end_time.astimezone(timezone('Asia/Seoul')).strftime("%Y-%m-%d %H:%M:%S.%f %Z")
    if db_room.state == schemas.RoomStateEnum.Wait:
        np += db_room.bot_skilled + db_room.bot_dumb

    return {
        'id': room_id,
        'state': db_room.state,
        "time_offset" : to,
        "time_duration" : td,
        'init_time': it,
        'start_time': st,
        'end_time': et,
        'server_time': int(datetime.now().timestamp() * 1000),  # 클라이언트가 자기 시계와의 차이를 보정하는 데 사용
        'name': db_room.name,
        'mode': db_room.mode,
        'has_password': not(db_room.password is None or db_room.password == ""),
        'bot_skilled': db_room.bot_skilled,
        'bot_dumb': db_room.bot_dumb,
        'max_persons': db_room.max_persons,
        'num_persons': np
    }


def read_non_end_rooms(db: Session = Depends(get_db)):
    # 종료 상태가 아닌 모든 방 목록 반환
    db_rooms = crud.get_non_end_rooms(db)
    if db_rooms is None:
        return None
        #raise HTTPException(status_code=404, detail="Room not found")
    
    rooms = []
    for room in db_rooms:
        to = -1
        td = -1
        it = ""
        st = ""
        et = ""
        np = len(room.persons)
        if room.time_offset is not None:
            to = room.time_offset
        if room.time_duration is not None:
            td = room.time_duration
        if room.init_time is not None:
            it = room.init_time.astimezone(timezone('Asia/Seoul')).strftime("%Y-%m-%d %H:%M:%S.%f %Z")
        if room.start_time is not None:
            st = room.start_time.astimezone(timezone('Asia/Seoul')).strftime("%Y-%m-%d %H:%M:%S.%f %Z")
        if room.end_time is not None:
            et = room.end_time.astimezone(timezone('Asia/Seoul')).strftime("%Y-%m-%d %H:%M:%S.%f %Z")
        if room.state == schemas.RoomStateEnum.Wait:
            np += room.bot_skilled + room.bot_dumb

        rooms.append({
            'id': room.id,
            'state': room.state,
            "time_offset" : to,
            "time_duration" : td,
            'init_time': it,
            'start_time': st,
            'end_time': et,
            'name': room.name,
            'mode': room.mode,
            'has_password': not(room.password is None or room.password == ""),
            'bot_skilled': room.bot_skilled,
            'bot_dumb': room.bot_dumb,
            'max_persons': room.max_persons,
            'num_persons': np
        })
    
    return rooms

def read_hands(room_id: int, limit: int = 6, db: Session = Depends(get_db)):
    # 해당 방에서 사람들이 낸 손 목록 limit개 반환 (마지막으로 낸 손이 마지막 인덱스)
    return format_hands(crud.get_hands_with_person(db, room_id=room_id, limit=limit))

def read_all_hands(room_id: int, db: Session = Depends(get_db)):
    # 해당 방에서 사람들이 낸 손 목록 모두 반환 (가장 먼저 낸 손이 [0]번째 인덱스, 마지막으로 낸 손이 마지막 인덱스)
    return format_hands(crud.get_hands_with_person(db, room_id=room_id))

def format_hands(hands):
    ret = []
    for hand in hands:
        ret.append({
            'team': hand.team,
            'name': hand.name,
            'is_human': hand.is_human,
            'hand': int(hand.hand),
            'score': hand.score,
            'time': hand.time.astimezone(timezone('Asia/Seoul')).strftime("%Y-%m-%d %H:%M:%S.%f %Z"),
            'room_id': hand.room_id,
            #'person_id': hand.person_id
        })
    return ret

def read_game(room_id: int, db: Session = Depends(get_db)):
    # 해당 방의 사람들의 {순위, 팀 번호, 이름, 방장 여부, 점수, win, draw, lose, 방 번호} 반환
    # person_id가 -1이 아닌 값으로 주어지는 경우, 해당 사람이 있으면 그 사람은 항상 목록의 0번째 인덱스에 정렬

    games = crud.get_games_with_person(db, room_id=room_id)
    # 점수가 같다면 이긴 횟수가 많을수록 높은 순위, 이긴 횟수도 같다면 비긴 횟수가 많을수록 높은 순위
    # (많이 낼수록 유리)

    games.sort(key=lambda e: (e.score, e.win, e.draw), reverse=True)
    ret = []
    for index, game in enumerate(games):
        ret.append({
            'rank': index + 1, # 순위는 점수가 가장 높은 사람이 1
            'team': game.team,
            'name': game.name,
            'is_host': game.is_host,
            'is_human': game.is_human,
            'score': game.score,
            'win': game.win,
            'draw': game.draw,
            'lose': game.lose,
            'room_id': game.room_id,
            #'person_id': game.person_id
        })
    return ret

"""
@app.get("/profile/{room_id}/{person_id}")
def read_profile(room_id: int, person_id: int, db: Session = Depends(get_db)):
    # 해당 방의 특정 사람의 {팀 번호, 이름, 방장 여부, 방 번호, 개인 번호} 반환
    game = crud.get_game(db, room_id=room_id, person_id=person_id)
    if game is None:
        return None
        #raise HTTPException(status_code=404, detail="Game not found")
    person = crud.get_person(db, person_id=person_id)
    if person is None:
        return None
        #raise HTTPException(status_code=404, detail="Person not found")
    return {
        'team': game.team,
        'name': person.name,
        'is_host': game.is_host,
        'room_id': game.room_id,
        'person_id': game.person_id
    }

@app.get("/person/{person_id}")
def read_person(person_id: int, db: Session = Depends(get_db)):
    return crud.get_person(db, person_id)

@app.get("/person/list")
def read_persons(db: Session = Depends(get_db)):
    # (디버깅 용도)
    return crud.get_persons(db)

@app.get("/game/list")
def read_all_games(db: Session = Depends(get_db)):
    # (디버깅 용도)
    return crud.get_games(db)
"""

async def skilled_bot_ai(room_id: int, bot_id: int, db: Session = Depends(get_db)):
    # 1. 손 입력 받기 시작 전에는 0.1 ~ 1.5초마다 방 상태를 보고, 손을 낼 수 있는 상황이 되면 2.의 과정으로 넘어간다. 아니면 1.을 반복한다.
    # 2.1. Normal 모드:  현재 보이는 마지막 손을 불러오고, 이로부터 또 0.2 ~ 0.3초 지났을 때 아까 불러온 손을 이기는 손을 낸다. 마지막 손을 내고 1.0 ~ 1.3초 지났을 때 2.를 반복한다.
    # 2.2. Limited 모드: 현재 보이는 마지막 손을 불러오고, 이를 이기는 손을 낼 수 있는 상태이면 이로부터 0.2 ~ 0.3초 지났을 때 이기는 손을 낸 후에 1.0 ~ 1.3초 기다렸다가 2.를 반복한다.
    #                                                    이를 이기는 손을 낼 수 없는 상태이면 0.2 ~ 0.3초 기다렸다가 2.를 반복한다.
    # 손을 불러오는 시점에 먼저 DB로부터 방(Room) 상태를 확인하여, 만약 end_time이 None이 아니거나 방이 End 상태이면 종료한다.
    # 종료할 때 해당 봇의 person 정보는 삭제되지 않는다.
    # 봇은 본질적으로 broadcast 등의 네트워크 응답을 일절 받을 수 없다.
    # 방 상태와 마지막 손은 DB가 아니라 hManager(메모리)에서 읽는다.
    while True:
        status = hManager.get_status(room_id)
        if status is None:
            # 방이 끝났거나 없음
            bManager.release_bot(bot_id)
            return
        started, mode, old_hand = status
        if started and old_hand is not None:
            await asyncio.sleep(0.2 + random.random() * 0.1)

            new_hand = (old_hand + 2) % 3
            last_hand = hManager.get_last_hand(room_id, bot_id)

            if mode == schemas.RoomModeEnum.Limited and last_hand == new_hand:
                await asyncio.sleep(0.2 + random.random() * 0.1)
            else:
                hand_data, error_code = hManager.play_hand(room_id, bot_id, new_hand)
                if error_code == 0:
                    task1 = asyncio.create_task(cManager.broadcast_json("hand", "hand_data", hand_data, room_id))
                    task2 = asyncio.create_task(asyncio.sleep(1.0 + random.random() * 0.3))
                    await task1
                    await task2
                else:
                    # 손이 거절되면 잠깐 쉬었다가 다시 시도 (쉬지 않고 계속 시도하지 않게 함)
                    await asyncio.sleep(0.2)
        else:
            await asyncio.sleep(0.1 + random.random() * 1.4)

async def dumb_bot_ai(room_id: int, bot_id: int, db: Session = Depends(get_db)):
    # 1. 손 입력 받기 시작 전에는 0.1 ~ 1.5초마다 방 상태를 보고, 손을 낼 수 있는 상황이 되면 2.의 과정으로 넘어간다. 아니면 1.을 반복한다.
    # 2.1. Normal 모드:  현재 보이는 마지막 손을 불러오고, 이로부터 또 0.2 ~ 0.8초 지났을 때 아까 불러온 손을 이기는 손을 낸다. 마지막 손을 내고 1.0 ~ 1.3초 지났을 때 2.를 반복한다.
    # 2.2. Limited 모드: 현재 보이는 마지막 손을 불러오고, 이를 이기는 손을 낼 수 있는 상태이면 이로부터 0.2 ~ 0.8초 지났을 때 이기는 손을 낸 후에 1.0 ~ 1.3초 기다렸다가 2.를 반복한다.
    #                                                    이를 이기는 손을 낼 수 없는 상태이면 0.2 ~ 0.8초 기다렸다가 2.를 반복한다.
    # 손을 불러오는 시점에 먼저 DB로부터 방(Room) 상태를 확인하여, 만약 end_time이 None이 아니거나 방이 End 상태이면 종료한다.
    # 종료할 때 해당 봇의 person 정보는 삭제되지 않는다.
    # 봇은 본질적으로 broadcast 등의 네트워크 응답을 일절 받을 수 없다.
    # 방 상태와 마지막 손은 DB가 아니라 hManager(메모리)에서 읽는다.
    while True:
        status = hManager.get_status(room_id)
        if status is None:
            # 방이 끝났거나 없음
            bManager.release_bot(bot_id)
            return
        started, mode, old_hand = status
        if started and old_hand is not None:
            await asyncio.sleep(0.2 + random.random() * 0.6)

            new_hand = (old_hand + 1) % 3
            last_hand = hManager.get_last_hand(room_id, bot_id)

            if mode == schemas.RoomModeEnum.Limited and last_hand == new_hand:
                await asyncio.sleep(0.2 + random.random() * 0.6)
            else:
                hand_data, error_code = hManager.play_hand(room_id, bot_id, new_hand)
                if error_code == 0:
                    task1 = asyncio.create_task(cManager.broadcast_json("hand", "hand_data", hand_data, room_id))
                    task2 = asyncio.create_task(asyncio.sleep(1.0 + random.random() * 0.3))
                    await task1
                    await task2
                else:
                    # 손이 거절되면 잠깐 쉬었다가 다시 시도 (쉬지 않고 계속 시도하지 않게 함)
                    await asyncio.sleep(0.2)
        else:
            await asyncio.sleep(0.1 + random.random() * 1.4)

# 코루틴을 활용하여 방의 게임 시간을 관리
# 하나의 방이 Playing 상태로 바뀔 때(start 요청을 받을 때) asyncio task를 생성하여 예약한 시간만큼 기다린다.
# 입력을 받기 시작할 때 한 번 broadcast로 메시지를 보내고, 게임이 종료될 때 한 번 더 broadcast로 메시지를 보낸다.
# broadcast를 보내는 동안에는 함수를 blocking하지 않는다. 즉, broadcast 시간이 늦어져도 총 게임 시간에는 영향을 주지 않는다.
async def manage_time_for_room(room_id: int, time_offset: int, time_duration: int, db: Session = Depends(get_db)):
    if time_offset < 0:
        time_offset = 0
    if time_duration < 1:
        time_duration = 1

    #lock.acquire()
    init_data = {
        "room": read_room(room_id, db),
        "hand_list": read_all_hands(room_id, db),
        "game_list": read_game(room_id, db)
    }
    #lock.release()
    task1 = asyncio.create_task(cManager.broadcast_json("start", "init_data", init_data, room_id))
    task2 = asyncio.create_task(asyncio.sleep(time_offset))
    await task1
    await task2
    
    #lock.acquire()
    crud.update_room_to_start(db, room_id)
    hManager.mark_started(room_id)
    room = read_room(room_id, db)
    #lock.release()
    task1 = asyncio.create_task(cManager.broadcast_json("start", "room_start", room, room_id))
    task2 = asyncio.create_task(asyncio.sleep(time_duration))
    await task1
    await task2

    # 손 입력을 먼저 막고, 이미 받아들인 손이 DB에 모두 저장될 때까지 기다린 뒤에 결과를 읽는다.
    hManager.mark_ended(room_id)
    await asyncio.to_thread(hand_writer.flush)
    crud.update_room_end_time(db, room_id)  # 백엔드 자체에서 시간으로 입력 가능 여부를 판단하면 안 되고, 함수를 호출한 순간 무조건 결과 창 표시 상태로 변경해야 한다.
    hand_data = {
        "room": read_room(room_id, db),
        "hand_list": read_all_hands(room_id, db),
        "game_list": read_game(room_id, db)
    }
    #lock.release()
    task1 = asyncio.create_task(cManager.broadcast_json("end", "hand_data", hand_data, room_id))
    task2 = asyncio.create_task(asyncio.sleep(crud.END_WAITING_TIME))
    await task1
    await task2

    #lock.acquire()
    hManager.end_for_room(room_id)
    old_room = crud.update_room_to_end(db, room_id)    # 방을 End 페이즈로 바꾸고 모든 인원을 새 방으로 이동
    old_games = crud.get_games_in_room(db, room_id, True)
    #lock.release()

    # 옮겨야 하는 정보?
    # 1. 사람, 팀, 방장 권한
    # 2. 게임 방 이름, 모드, 비밀번호, 숙련봇 수, 트롤봇 수, 최대 인원
    # 방에 있던 사람 일부가 접속을 끊은 경우, 이 사람들은 새 방으로 입장시키지 말아야 한다.
    # 접속을 끊은 사람 중에 방장이 있다면?
    connected_persons = list(map(lambda e: e[1], cManager.find_all_connections_by_room_id(room_id)))
    new_host_id = -1
    for g in old_games:
        if g.is_host:
            if g.person_id in connected_persons:
                new_host_id = g.person_id
                #lock.acquire()
                new_room, _ = crud.create_room_and_enter(db, g.person_id, old_room.name, old_room.mode, old_room.password)
                crud.update_room_setting(db, new_room.id, bot_skilled=old_room.bot_skilled, bot_dumb=old_room.bot_dumb, max_persons=old_room.max_persons)
                #lock.release()
                break
            elif len(connected_persons) == 0:
                return
            else:
                # 방장 이양 후 방 생성
                new_host_id = connected_persons[0]
                #lock.acquire()
                new_room, _ = crud.create_room_and_enter(db, connected_persons[0], old_room.name, old_room.mode, old_room.password)
                crud.update_room_setting(db, new_room.id, bot_skilled=old_room.bot_skilled, bot_dumb=old_room.bot_dumb, max_persons=old_room.max_persons)
                #lock.release()
                break
    #lock.acquire()
    for person_id in connected_persons:
        if person_id != new_host_id:
            crud.update_room_to_enter(db, new_room.id, person_id, old_room.password)
        cManager.change_room_id(person_id, new_room.id)
        crud.update_game_for_team(db, new_room.id, person_id, crud.get_game(db, room_id, person_id).team)
    # 해당 방 전체에게 입장 데이터(방 정보 및 전적(사람) 목록) 응답
    join_data = {"room": read_room(new_room.id, db), "game_list": read_game(new_room.id, db)}
    #lock.release()
    await cManager.broadcast_json("end", "join_data", join_data, new_room.id)
    room_list_dirty_bit.set()

# 방의 시간 관리 함수를 돌리는 스레드에서 봇을 함께 비동기로 돌리도록 함
async def run_game_for_room(room_id: int, time_offset: int, time_duration: int):
    # 봇 person을 봇 풀에서 가져오거나 중복되지 않게 새로 만들어 가져온다.
    # 스레드를 새로 만들어 그 스레드에서 skilled_bot_ai()를 돌린다!

    # DB 세션을 새로 만들어서, 스레드 당 하나의 세션을 가지도록 해야 여러 스레드가 DB에 동시에 접근해서 생기는 문제가 발생하지 않는다.
    db = SessionLocal()
    try:
        #lock.acquire()
        room = crud.get_room(db, room_id)
        #lock.release()
        if room is None:
            return
        tasks = []
        #lock.acquire()
        for _ in range(room.bot_skilled):
            bot_id = bManager.get_skilled_bot(room_id, db).id
            _, error_code = crud.update_room_to_enter_bot(db, room_id, bot_id)
            if error_code != 0:
                print("skilled bot enter failed: error_code " + str(error_code))
                pass
            tasks.append(skilled_bot_ai(room_id, bot_id, db))
        for _ in range(room.bot_dumb):
            bot_id = bManager.get_dumb_bot(room_id, db).id
            _, error_code = crud.update_room_to_enter_bot(db, room_id, bot_id)
            if error_code != 0:
                print("dumb bot enter failed: error_code " + str(error_code))
            tasks.append(dumb_bot_ai(room_id, bot_id, db))
            
        hManager.initialize_for_room(room_id, db)
        #lock.release()

        tasks.append(manage_time_for_room(room_id, time_offset, time_duration, db))
        await asyncio.gather(*tasks)
    finally:
        db.close()

# 멀티스레드로 방의 시간 관리 함수를 돌려서, 요청을 보낸 사람의 접속이 끊어져서 메인 스레드에서 Exception이 발생하더라도 끝까지 게임이 진행될 수 있게 함
def manage_time_for_room_threading(room_id: int, time_offset: int, time_duration: int):
    asyncio.set_event_loop(asyncio.new_event_loop())
    asyncio.get_event_loop().run_until_complete(run_game_for_room(room_id, time_offset, time_duration))
    #asyncio.run(run_game_for_room(room_id, time_offset, time_duration))

async def remove_dormancy_person(db: Session):
    wait_rooms = crud.get_wait_rooms(db)
    for room in wait_rooms:
        for game in room.persons:
            if crud.check_person_dormancy(db, game.person_id, 10):
                # 대기 방에서 10분 이상 아무 활동을 하지 않은 유저는 강제로 방 목록 화면으로 보낸다.
                con = cManager.find_connection_by_person_id(game.person_id)
                _, error_code = crud.update_room_to_quit(db, game.room_id, game.person_id)
                if error_code == 0:
                    if con is not None:
                        cManager.change_room_id(game.person_id, -1)
                        try:
                            await run_in_loop(ConnectionManager.send_json("dormancy", "quit", "room_list", read_non_end_rooms(db), con[0]), con[3])
                        except Exception:
                            # 전송에 실패하더라도 주기 관리 스레드가 멈추지 않게 함
                            traceback.print_exc()
                    await cManager.broadcast_json("dormancy", "game_list", read_game(game.room_id, db), game.room_id)
                    room_list_dirty_bit.set()

async def auto_refresh_room_list(db: Session):
    if room_list_dirty_bit.is_set():
        room_list_dirty_bit.clear()
        if len(cManager.find_all_connections_by_room_id(-1)) > 0:
            obj = {}
            obj["request"] = "auto_refresh"
            obj["response"] = "success"
            obj["type"] = "room_list"
            obj["data"] = read_non_end_rooms(db)
            await cManager.send_to_room(obj, -1)

async def periodic_manager(time_interval: int):
    # DB 세션을 새로 만들어서, 스레드 당 하나의 세션을 가지도록 해야 여러 스레드가 DB에 동시에 접근해서 생기는 문제가 발생하지 않는다.
    db = SessionLocal()
    try:
        crud.delete_non_end_rooms(db)
        while True:
            tasks = []
            tasks.append(remove_dormancy_person(db))
            tasks.append(auto_refresh_room_list(db))
            tasks.append(asyncio.sleep(time_interval))
            await asyncio.gather(*tasks)
    finally:
        db.close()

def periodic_manager_threading(time_interval: int):
    if time_interval < 1:
        time_interval = 1
    asyncio.set_event_loop(event_loop_for_periodic_manager)
    asyncio.get_event_loop().run_until_complete(periodic_manager(time_interval))
    #asyncio.run(periodic_manager(time_interval))
    
async def after_signin(websocket: WebSocket, person_id: int, db: Session = Depends(get_db)):
    while True:
        # 클라이언트의 요청 대기
        try:
            data = await websocket.receive_json(mode=JSON_RECEIVING_MODE)
            request = data["request"]
            room_id = cManager.get_room_id(person_id)
            crud.update_person_last_activity(db, person_id)
        except json.decoder.JSONDecodeError:
            # JSON 형식이 아닌 문자열을 클라이언트에서 보낸 경우 발생
            await ConnectionManager.send_text("", "error", "Bad request.", websocket)
            continue
        except KeyError:
            # JSON에 "request"라는 key가 없는 경우 발생
            await ConnectionManager.send_text("", "error", "Bad request.", websocket)
            continue
        except WebSocketDisconnect:
            raise
        except TypeError:
            # TypeError의 경우 데이터 스키마가 변경된 경우에 발생하는 것으로 알려져 있음
            await ConnectionManager.send_text("", "error", "Internal server error.", websocket)
            traceback.print_exc()
            print("Data migration required!")
            raise
        except:
            await ConnectionManager.send_text("", "error", "Internal server error.", websocket)
            traceback.print_exc()
            print("Internal server error")
            raise

        if request == "refresh":
            # 방 목록 화면에서 방 목록 새로고침 요청
            # 연결이 끊긴 상태가 아니라면...
            await ConnectionManager.send_json("refresh", "success", "room_list", read_non_end_rooms(db), websocket)

        elif request == "join":
            # 방 입장 요청

            # 방 비밀번호는 다음과 같이 처리한다.
            # 1. 사용자가 입장할 방 선택
            # 2. 프론트엔드에서 비밀번호가 포함되지 않은 정보로 방 입장 요청 (그 방이 비밀 방이더라도)
            # 3. 백엔드에서 해당 방의 최신 정보와 비교하여, 비밀번호가 필요 없는 방이면 입장 성공 응답, 비밀번호가 필요한 방이면 해당 방의 최신 정보와 함께 입장 실패 응답
            # 4. 프론트엔드에서 비밀번호 입력 창을 표시하고 사용자가 비밀번호 입력
            # 5. 프론트엔드에서 비밀번호가 포함된 정보로 방 입장 재요청
            # 6. 백엔드에서 해당 방의 최신 정보와 비교하여, 비밀번호가 필요 없는 방이거나 비밀번호가 필요한 방이지만 비밀번호가 같은 경우 입장 성공 응답, 비밀번호가 필요한 방이고 비밀번호가 틀린 경우 입장 실패 응답

            # 비밀번호를 처리함에 있어 해시 함수가 필요하겠지? 복호화가 불가능한 해시 함수이면 좋겠다. 다만 같은 문자열은 같은 해시 문자열을 가지므로 둘이 같은지 비교하는 것은 가능하다.
            # 언제 암호화를 해야 하지? 프론트엔드에서 전송할 때? 백엔드에서 받고 나서?

            # 방에 입장하면 네 가지 변경이 필요하다.
            # 1. Game 오브젝트 생성해서 DB에 저장
            # 2. ConnectionManager에서 해당 유저의 방 번호 변경
            # 3. 해당 유저가 접속한 방의 모든 사람들(본인 포함)에게 최신 전적(사람) 목록 전송
            
            if room_id != -1:
                await ConnectionManager.send_text("join", "error", "You are already in a room.", websocket)
                continue

            _, error_code = crud.update_room_to_enter(db, data.get("room_id", -1), person_id, data.get("password"))
            if error_code == 0:
                cManager.change_room_id(person_id, data["room_id"])
                # 해당 방 전체에게 입장 데이터(방 정보 및 전적(사람) 목록) 응답
                join_data = {"room": read_room(data["room_id"], db), "game_list": read_game(data["room_id"], db)}
                await cManager.broadcast_json("join", "join_data", join_data, data["room_id"])
                room_list_dirty_bit.set()
            elif error_code == 1:
                await ConnectionManager.send_text("join", "error", "Room not found.", websocket)
            elif error_code == 2:
                await ConnectionManager.send_text("join", "error", "Cannot join in non-wait room.", websocket)
            elif error_code == 3:
                await ConnectionManager.send_text("join", "error", "Person not found.", websocket)
            elif error_code == 4:
                # 비밀번호 불일치
                await ConnectionManager.send_json("join", "error_refresh", "room", read_room(data["room_id"], db), websocket)
            elif error_code == 5:
                await ConnectionManager.send_text("join", "error", "The same person has already entered in non-end room.", websocket)
            elif error_code == 6:
                await ConnectionManager.send_text("join", "error", "Room is full.", websocket)

        elif request == "create":
            # 방 생성 요청
            if room_id != -1:
                await ConnectionManager.send_text("create", "error", "You are already in a room.", websocket)
                continue

            # https://stackoverflow.com/questions/43634618/how-do-i-test-if-int-value-exists-in-python-enum-without-using-try-catch
            mode = data.get("mode", 0)
            if mode not in iter(schemas.RoomModeEnum):
                await ConnectionManager.send_text("create", "error", "Bad request: mode", websocket)
                continue

            room, error_code = crud.create_room_and_enter(db, person_id, data.get("room_name"), schemas.RoomModeEnum(mode), data.get("password"))
            if error_code == 0:
                cManager.change_room_id(person_id, room.id)
                # 개인에게 입장 데이터(방 정보 및 전적(사람) 목록) 응답
                join_data = {"room": read_room(room.id, db), "game_list": read_game(room.id, db)}
                await ConnectionManager.send_json("create", "success", "join_data", join_data, websocket)
                room_list_dirty_bit.set()
            elif error_code == 2:
                await ConnectionManager.send_text("create", "error", "Bad request.", websocket)
            elif error_code == 3:
                await ConnectionManager.send_text("create", "error", "Person not found.", websocket)
            elif error_code == 5:
                await ConnectionManager.send_text("create", "error", "The same person has already entered in non-end room.", websocket)

        elif request == "setting":
            # 방 설정 변경 요청
            if room_id == -1:
                await ConnectionManager.send_text("setting", "error", "You are not in any room.", websocket)
                continue

            # 관리자 권한이 있는 사람이 보낸 요청인지 확인
            db_person = crud.get_person(db, person_id)
            if db_person is None:
                await ConnectionManager.send_text("setting", "error", "Person not found.", websocket)
                continue

            game = crud.get_game(db, room_id, person_id)
            if game is None:
                await ConnectionManager.send_text("setting", "error", "You are not in that room.", websocket)
                continue
            elif not game.is_host:
                await ConnectionManager.send_text("setting", "error", "Only the host can change the room settings.", websocket)
                continue

            mode = data.get("mode")
            if mode is not None:
                if mode not in iter(schemas.RoomModeEnum):
                    await ConnectionManager.send_text("setting", "error", "Bad request: mode", websocket)
                    continue
                mode = schemas.RoomModeEnum(mode)

            room, error_code = crud.update_room_setting(db, room_id, name=data.get("name"), mode=mode, \
                password=data.get("password"), bot_skilled=data.get("bot_skilled"), bot_dumb=data.get("bot_dumb"), max_persons=data.get("max_persons"))
            if error_code == 0:
                await cManager.broadcast_json("setting", "room", read_room(room.id, db), room.id)
                room_list_dirty_bit.set()
            elif error_code == 1:
                await ConnectionManager.send_text("setting", "error", "Room not found.", websocket)
            elif error_code == 2:
                await ConnectionManager.send_text("setting", "error", "Cannot change the settings of the non-wait room.", websocket)
            elif error_code == 3:
                await ConnectionManager.send_text("setting", "error", "Bad request: name", websocket)
            elif error_code == 13:
                await ConnectionManager.send_text("setting", "error", "Bad request: password", websocket)
            elif error_code == 23:
                await ConnectionManager.send_text("setting", "error", "Bad request: max_persons", websocket)
            elif error_code == 33:
                await ConnectionManager.send_text("setting", "error", "Bad request: bot_skilled", websocket)
            elif error_code == 43:
                await ConnectionManager.send_text("setting", "error", "Bad request: bot_dumb", websocket)
            elif error_code == 53:
                await ConnectionManager.send_text("setting", "error", "Bad request: exceed max_persons", websocket)
            

        elif request == "team":
            # 팀 변경 요청
            if room_id == -1:
                await ConnectionManager.send_text("team", "error", "You are not in any room.", websocket)
                continue
            
            _, error_code = crud.update_game_for_team(db, room_id, person_id, data.get("team", -1))
            if error_code == 0:
                await cManager.broadcast_json("team", "game_list", read_game(room_id, db), room_id)
            elif error_code == 1:
                await ConnectionManager.send_text("team", "error", "Room not found.", websocket)
            elif error_code == 2:
                await ConnectionManager.send_text("team", "error", "Cannot change the team in the non-wait room.", websocket)
            elif error_code == 3:
                await ConnectionManager.send_text("team", "error", "You are not in that room.", websocket)
            elif error_code == 4:
                await ConnectionManager.send_text("team", "error", "Bad request.", websocket)

        elif request == "hand":
            # 손 입력 요청
            # 해당 방에 새로운 손 추가
            if room_id == -1:
                await ConnectionManager.send_text("hand", "error", "You are not in any room.", websocket)
                continue

            hand = data.get("hand", -1)
            if hand not in iter(schemas.HandEnum):
                await ConnectionManager.send_text("hand", "error", "Bad request: hand", websocket)
                continue

            # 검사, 점수 계산, 방송 데이터 생성을 메모리에서 처리하고 DB 저장은 HandWriter에 맡긴다.
            # 같은 사람이 MIN_HAND_INTERVAL 안에 다시 내는 손도 여기서 막는다. (오류 코드 8)
            hand_data, error_code = hManager.play_hand(room_id, person_id, int(hand), MIN_HAND_INTERVAL)
            if error_code == -1:
                # 플레이 중인 방이 메모리에 없음: 대기 중이거나, 시작 준비 중이거나, 끝난 방
                room = crud.get_room(db, room_id)
                if room is None:
                    error_code = 5
                elif room.state != schemas.RoomStateEnum.Play:
                    error_code = 1
                else:
                    error_code = 2
            if error_code == 0:
                await cManager.broadcast_json("hand", "hand_data", hand_data, room_id)
            elif error_code == 8:
                await ConnectionManager.send_text("hand", "error", "Too fast.", websocket)
            elif error_code == 1 or error_code == 11:
                await ConnectionManager.send_text("hand", "error", "Room is not in a play mode.", websocket)
            elif error_code == 2 or error_code == 12:
                await ConnectionManager.send_text("hand", "error", "Game not started yet.", websocket)
            elif error_code == 3 or error_code == 13:
                await ConnectionManager.send_text("hand", "error", "Person not found.", websocket)
            elif error_code == 4:
                await ConnectionManager.send_text("hand", "error", "Initial hand not found.", websocket)
            elif error_code == 5 or error_code == 15:
                await ConnectionManager.send_text("hand", "error", "Room not found.", websocket)
            elif error_code == 6 or error_code == 16:
                await ConnectionManager.send_text("hand", "error", "Game has ended.", websocket)
            elif error_code == 7:
                await ConnectionManager.send_text("hand", "error", "Cannot play the same hand in a row. (limited mode)", websocket)
                
        elif request == "quit":
            # 나가기 요청
            # 대기 중인 방일 경우에, 해당 방에 해당 사람이 있으면 제거
            if room_id == -1:
                await ConnectionManager.send_text("quit", "error", "You are not in any room.", websocket)
                continue

            _, error_code = crud.update_room_to_quit(db, room_id, person_id)
            if error_code == 0:
                cManager.change_room_id(person_id, -1)
                await ConnectionManager.send_text("quit", "success", "Successfully left the room.", websocket)
                await cManager.broadcast_json("quit", "game_list", read_game(room_id, db), room_id)
                room_list_dirty_bit.set()
            elif error_code == 1:
                await ConnectionManager.send_text("quit", "error", "Room not found.", websocket)
            elif error_code == 2:
                await ConnectionManager.send_text("quit", "error", "Cannot quit from non-wait room.", websocket)
            elif error_code == 3:
                await ConnectionManager.send_text("quit", "error", "Person not found.", websocket)
            elif error_code == 4:
                await ConnectionManager.send_text("quit", "error", "You are not in that room.", websocket)
        
        elif request == "signout":
            # 로그아웃 요청
            # 접속 종료
            
            # 요청을 날릴 때 있던 곳이 대기 방이면 퇴장 처리도 한다.
            # 방 목록 화면에 있었거나 플레이 중인 방에 있었어도 로그아웃이 가능하지만, 퇴장 처리는 되지 않는다.
            if room_id != -1:
                _, error_code = crud.update_room_to_quit(db, room_id, person_id)
                if error_code == 0:
                    cManager.change_room_id(person_id, -1)
                    await cManager.broadcast_json("signout", "game_list", read_game(room_id, db), room_id)
                    room_list_dirty_bit.set()

            await ConnectionManager.send_text("signout", "success", "Successfully signed out.", websocket)
            await cManager.close(websocket)
            return

        elif request == "start":
            # 게임 시작 요청

            if room_id == -1:
                await ConnectionManager.send_text("start", "error", "You are not in any room.", websocket)
                continue

            # 해당 방의 상태 변경
            # 시작 후 time_offset 초 후부터 time_duration 초 동안 손 입력을 받음
            room = read_room(room_id, db)
            if room is None:
                await ConnectionManager.send_text("start", "error", "Room not found.", websocket)
                continue

            # 관리자 권한이 있는 사람이 보낸 요청인지 확인
            db_person = crud.get_person(db, person_id)
            if db_person is None:
                await ConnectionManager.send_text("start", "error", "Person not found.", websocket)
                continue

            game = crud.get_game(db, room_id, person_id)
            if game is None:
                await ConnectionManager.send_text("start", "error", "You are not in that room.", websocket)
                continue
            elif not game.is_host:
                await ConnectionManager.send_text("start", "error", "Only the host can start the game.", websocket)
                continue

            if room["state"] == schemas.RoomStateEnum.Wait:
                crud.update_room_to_play(db, room_id=room_id, \
                    time_offset=data.get("time_offset", 5), time_duration=data.get("time_duration", 60))
                room_list_dirty_bit.set()

                # https://tech.buzzvil.com/blog/asyncio-no-1-coroutine-and-eventloop/
                # 멀티스레드를 사용하여, start 요청을 보낸 사람(방장)이 접속 종료 시 해당 방의 게임이 멈춰버리던 문제 해결
                threading.Thread(target=manage_time_for_room_threading, args=(room_id, data.get("time_offset", 5), data.get("time_duration", 60))).start()
            else:
                await ConnectionManager.send_text("start", "error", "Room is not in a wait mode.", websocket)

        else:
            # 오류 메시지 응답
            await ConnectionManager.send_text("", "error", "Bad request.", websocket)

threading.Thread(target=periodic_manager_threading, args=(3,), daemon=True).start()
