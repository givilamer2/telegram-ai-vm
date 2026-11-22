"""Forward a sample of live Douyin comments to an existing YouTube chat."""

import asyncio
import logging
from queue import Empty, Full, Queue
import re
import sys
from threading import Event, Thread
from time import monotonic

from douyin_live_toolkit.config import Settings
from douyin_live_toolkit.room import DouyinRoomResolver, RoomResolveError
from douyin_live_toolkit.vendor.douyinlivewebfetcher.douyin_pb import ChatMessage
from douyin_live_toolkit.ws_client import LiveWebSocketClient
from googleapiclient.errors import HttpError
from streamget.platforms.douyin.live_stream import DouyinLiveStream

from scheduled_youtube import youtube_client


class Comments:
    live_ended = False

    def __init__(self):
        self.pending = Queue(maxsize=8)

    def dispatch(self, method, payload):
        if method != 'WebcastChatMessage':
            return
        try:
            comment = ChatMessage().parse(payload)
            text = ' '.join(comment.content.split())[:150]
            if text and not re.search(r'https?://|www\.', text, re.I):
                name = ' '.join(comment.user.nick_name.split())[:32] or 'Douyin viewer'
                self.pending.put_nowait((monotonic(), f'{name}: {text}'))
        except (ValueError, TypeError, Full):
            return


class SocketDiagnostics(logging.Handler):
    def emit(self, record):
        error = record.exc_info[1] if record.exc_info else record.args[0] if record.args else None
        if isinstance(error, Exception):
            field = next((field for field in ('roomId', 'ttwid', '__ac_nonce') if field in str(error)), '')
            print(f'CHAT_SOCKET_ERROR {type(error).__name__} {field}', flush=True)


class LiveRoomResolver(DouyinRoomResolver):
    def __init__(self, live_id, user_agent, room_id=None):
        super().__init__(live_id, user_agent)
        if room_id:
            self._room_id = room_id

    def _ac_nonce_and_signature(self):
        if getattr(self, 'no_challenge', False):
            return '', ''
        try:
            return super()._ac_nonce_and_signature()
        except RoomResolveError as error:
            if str(error) != '无法获取 __ac_nonce':
                raise
            self.no_challenge = True
            return '', ''

    @property
    def room_id(self):
        if self._room_id is None:
            stream = DouyinLiveStream(cookies=None)
            response = asyncio.run(asyncio.wait_for(
                stream.fetch_web_stream_data(f'https://live.douyin.com/{self.live_id}'), 20,
            ))
            room_id = str(response.get('id_str') or response.get('id') or '')
            if not re.fullmatch(r'\d{7,24}', room_id):
                raise RuntimeError('No valid room ID')
            self._room_id = room_id
        return self._room_id


def active_chat(client, broadcast_id, visibility):
    items = client.liveBroadcasts().list(part='snippet,status', id=broadcast_id).execute()['items']
    if len(items) != 1:
        return None
    broadcast = items[0]
    if broadcast['status']['lifeCycleStatus'] != 'live' or broadcast['status']['privacyStatus'] != visibility:
        return None
    return broadcast['snippet'].get('liveChatId')


def forward(room, broadcast_id, *, visibility='unlisted', stop=None, client=None, wait_for_live=False, room_id=None):
    stop = stop if stop is not None else Event()
    client = client if client is not None else youtube_client()
    chat_id = active_chat(client, broadcast_id, visibility)
    deadline = monotonic() + 150
    while wait_for_live and not chat_id and monotonic() < deadline and not stop.wait(5):
        chat_id = active_chat(client, broadcast_id, visibility)
    if stop.is_set():
        return
    if not chat_id:
        raise RuntimeError('Broadcast has no active chat at the requested visibility')
    comments = Comments()
    settings = Settings(live_id=room, max_reconnect_attempts=5)
    reader = LiveWebSocketClient(settings, comments, LiveRoomResolver(room, settings.user_agent, room_id))
    reader_thread = Thread(target=reader.run_forever, daemon=True)
    reader_thread.start()
    print('CHAT_READY', flush=True)
    next_chat_check = monotonic() + 60
    next_post = 0
    previous = None
    posts = 0
    try:
        while reader_thread.is_alive() and not stop.is_set() and posts < 100:
            now = monotonic()
            if now >= next_chat_check:
                if active_chat(client, broadcast_id, visibility) != chat_id:
                    break
                next_chat_check = now + 60
            try:
                received, text = comments.pending.get(timeout=2)
            except Empty:
                continue
            now = monotonic()
            if stop.is_set() or now < next_post or now - received > 20 or text == previous:
                continue
            try:
                client.liveChatMessages().insert(part='snippet', body={'snippet': {
                    'liveChatId': chat_id,
                    'type': 'textMessageEvent',
                    'textMessageDetails': {'messageText': text},
                }}).execute()
            except HttpError as error:
                reason = error.error_details[0].get('reason') if error.error_details else None
                if reason == 'rateLimitExceeded' or error.status_code >= 500:
                    next_post = now + 60
                    continue
                if reason == 'messageTextInvalid':
                    next_post = now + 20
                    continue
                raise
            previous = text
            next_post = now + 20
            posts += 1
            print(f'CHAT_FORWARDED {posts}', flush=True)
    finally:
        reader.stop()
    print(f'CHAT_ENDED {posts}', flush=True)


def run_forwarder(room, broadcast_id, **options):
    socket_log = logging.getLogger('douyin_live_toolkit.ws_client')
    socket_log.propagate = False
    if not socket_log.handlers:
        socket_log.addHandler(SocketDiagnostics())
    try:
        internal = options.get('room_id')
        valid_room = re.fullmatch(r'\d{7,16}', room) or (internal == room and re.fullmatch(r'\d{7,24}', room))
        if not valid_room or not re.fullmatch(r'[A-Za-z0-9_-]{11}', broadcast_id):
            raise ValueError('Invalid relay identifiers')
        forward(room, broadcast_id, **options)
        return True
    except HttpError as error:
        reason = error.error_details[0].get('reason', '') if error.error_details else ''
        reason = reason if re.fullmatch(r'[A-Za-z0-9_]+', reason) else 'unknown'
        print(f'CHAT_FAILED HTTP {error.status_code} {reason}', flush=True)
    except Exception as error:
        print(f'CHAT_FAILED {type(error).__name__}', flush=True)
    return False


if __name__ == '__main__':
    if len(sys.argv) != 3 or not run_forwarder(*sys.argv[1:]):
        raise SystemExit(1)
