import logging
import re
import traceback
from datetime import datetime, timedelta, timezone
from urllib.parse import parse_qs, urlencode, urlparse, urlunparse

import ffmpeg
import yt_dlp as youtube_dl

from kickapi import KickAPI
from common.const import (CMD_YT_PLAYLISTCHECK, IMG_NO_THUMB,
                          MSG_BACKEND_ERROR, MSG_NO_VIDEOS,
                          MSG_YT_INVALID_PLAYLIST, RV_NO_VIDEOS)
from common.playlist_alc_ses import PlaylistComponent, PlaylistItem
from common.user_alc_ses import User
from common.utils import parse_isoduration
from server.db.base import AlchemicDB, UsesAlchemicDB

from .refreshmessageprocessor import RefreshMessageProcessor

_LOGGER = logging.getLogger(__name__)


class MessageProcessor(RefreshMessageProcessor):

    def interested_plus(self, msg):
        return msg.c(CMD_YT_PLAYLISTCHECK)

    def get_name(self):
        return "youtube"

    def __init__(self, db: AlchemicDB, **kwargs):
        super().__init__(db, **kwargs)
        self.youtube_cache = dict()
        self.kickapi = KickAPI()

    @staticmethod
    def programsUrl(plid):
        if plid[0] == '&':
            return f'https://m.youtube.com/watch?v={plid[1:]}'
        elif plid[0] in ('%', '>', '-'):
            return plid[1:]
        elif plid[0] == '|':
            return f'https://www.youtube.com/{plid[1:]}' if plid[1] == '@' else f'https://www.youtube.com/channel/{plid[1:]}/videos'
        elif plid[0] == '(':
            return f'https://www.youtube.com/channel/{plid[1:]}/streams'
        elif plid[0] == ')':
            return f'https://www.youtube.com/channel/{plid[1:]}/playlists'
        else:
            return f'https://m.youtube.com/playlist?list={plid}'

    @UsesAlchemicDB
    async def youtubeApiBuild(self, userid, **kwargs):
        db = kwargs.get('db', self.db)
        db.sk('_err', None)
        apikey = await User.get_settings(db, userid, 'youtube_apikey')
        if apikey and apikey not in self.youtube_cache:
            try:
                from googleapiclient.discovery import build
                self.youtube_cache[apikey] = build('youtube', 'v3', developerKey=apikey)
            except Exception:
                _LOGGER.warning(f'Cannot create youtube object: invalid apikey? {traceback.format_exc()}')
        return self.youtube_cache.get(apikey)

    async def processPlaylistCheck(self, msg, userid, executor):
        text = msg.f('text', (str,))
        if text:
            try:
                params = dict()
                plid = ''
                urlp = urlparse(text)
                if urlp and urlp.scheme:
                    params2 = parse_qs(urlp.query)
                    if not isinstance(params2, dict):
                        params2 = dict()
                    for np2, vp2 in params2.copy().items():
                        if np2.endswith('_mfzpm'):
                            params[np2[0:-6]] = vp2
                            del params2[np2]
                    urlp = urlp._replace(query=urlencode(params2, doseq=True))
                    text = urlunparse(urlp)
                else:
                    urlp = None
                if urlp.hostname.find('kick.com') >= 0 and (mo := re.search(r'^/([^/]+)/?$', urlp.path)):
                    playlist_dict = dict()
                    await executor(self.kick_get_channel_dict, mo.group(1), None, None, playlist_dict)
                    if '_err' in playlist_dict:
                        return msg.err(15, MSG_YT_INVALID_PLAYLIST)
                    plinfo = PlaylistComponent(
                        title=f'Videos from {playlist_dict.get("title", mo.group(1))}',
                        filter=self.process_filters(params),
                        conf=dict(channel=playlist_dict.get("id", mo.group(1))),
                        brand='-' + mo.group(1),
                        description=f'{playlist_dict.get("description", mo.group(1) + " Live streams")}'
                    )
                    return msg.ok(playlistinfo=plinfo)
                if urlp.hostname.find('twitch.tv') >= 0 and (mo := re.search(r'^/([^/]+)/?$', urlp.path)):
                    plinfo = PlaylistComponent(
                        title=f'{mo.group(1)} Live',
                        filter=self.process_filters(params),
                        conf=dict(channel=mo.group(1)),
                        brand='%' + text,
                        description=f'{mo.group(1)} Live streams'
                    )
                    return msg.ok(playlistinfo=plinfo)
                elif text.find('youtu') >= 0:
                    mo2 = re.search(r'v=([^&?/]+)', text)
                    if (mo2 := re.search(r'v=([^&?/]+)', text)) or (urlp.hostname.find('youtu.be') >= 0 and (mo2 := re.search(r'^/([^/]+)$', urlp.path))):
                        plid = "&" + mo2.group(1)
                        url = MessageProcessor.programsUrl(plid)
                    else:
                        mo2 = re.search(r'list=([^&?/]+)', text)
                        if mo2:
                            plid = mo2.group(1)
                            url = MessageProcessor.programsUrl(plid)
                        elif urlp:
                            mo2 = re.search(r'/channel/([^/]+)/?$', urlp.path)
                            mo3 = re.search(r'/@([^/]+)/?$', urlp.path)
                            if (mo2 or mo3) and (youtube := await self.youtubeApiBuild(userid)):
                                req = youtube.channels().list(part="contentDetails", **(dict(id=mo2.group(1)) if mo2 else dict(forUsername=mo3.group(1))))
                                resp = req.execute()
                                try:
                                    plid = resp['items'][0]['contentDetails']['relatedPlaylists']['uploads']
                                    url = MessageProcessor.programsUrl(plid)
                                except Exception:
                                    plid = '|'
                                    url = text
                            else:
                                mo2 = re.search(r'/(videos|streams|playlists)$', urlp.path)
                                plid = '|'
                                if mo2:
                                    if mo2.group(1)[0] == 's':
                                        plid = '('
                                    elif mo2.group(1)[0] == 'p':
                                        plid = ')'
                                else:
                                    urlp = urlp._replace(path=urlp.path + '/videos')
                                    text = urlunparse(urlp)
                                url = text
                        else:
                            return msg.err(20, MSG_YT_INVALID_PLAYLIST)
                else:
                    plid = '%' + text
                    url = text
                _LOGGER.debug("Youtube: Getting processPlaylistCheck " + url)
                ydl_opts = {
                    'ignoreerrors': True,
                    'quiet': True,
                    'playliststart': 1,
                    'playlistend': 100,
                    'extract_flat': True
                }
                playlist_dict = dict()
                try:
                    await executor(self.youtube_dl_get_dict, url, ydl_opts, playlist_dict)
                    if '_err' not in playlist_dict:
                        plinfo = PlaylistComponent(
                            title=playlist_dict['title'],
                            filter=self.process_filters(params),
                            conf=dict(channel=playlist_dict.get('uploader', playlist_dict['title'])),
                            brand=plid if len(plid) > 1 else plid + playlist_dict['id'],
                            description=playlist_dict.get('description', playlist_dict['title'])
                        )
                        return msg.ok(playlistinfo=plinfo)
                    else:
                        return msg.err(15, MSG_YT_INVALID_PLAYLIST)
                except Exception:
                    vinf = dict()
                    await executor(self.ffmpeg_get_dict, url, vinf)
                    if '_err' not in vinf:
                        plinfo = PlaylistComponent(
                            title=url,
                            filter=self.process_filters(params),
                            conf=dict(channel=url),
                            brand='>' + url,
                            description=''
                        )
                        try:
                            plinfo.title = vinf['format']['tags']['title']
                        except Exception:
                            pass
                        try:
                            plinfo.description = vinf['format']['tags']['comment']
                        except Exception:
                            pass
                        try:
                            plinfo.conf = dict(channel=vinf['format']['tags']['artist'])
                        except Exception:
                            pass
                        return msg.ok(playlistinfo=plinfo)
                    else:
                        _LOGGER.error(traceback.format_exc())
                        return msg.err(16, MSG_YT_INVALID_PLAYLIST)
            except Exception:
                _LOGGER.error(traceback.format_exc())
                return msg.err(11, MSG_BACKEND_ERROR)
        else:
            return msg.err(17, MSG_YT_INVALID_PLAYLIST)

    def duration2int(self, val):
        mo = re.search(r"^([0-9]+)$", val)
        if mo:
            return int(mo.group(1))
        mo = re.search(r"^([0-9]+):([0-9]{2})$", val)
        if mo:
            return int(mo.group(1)) * 60 + int(mo.group(2))
        mo = re.search(r"^([0-9]+):([0-9]{2}):([0-9]{2})$", val)
        if mo:
            return int(mo.group(1)) * 3600 + int(mo.group(2)) * 60 + int(mo.group(3))
        else:
            return 0

    def kick_get_channel_dict(self, channel_name, min_date, max_date, out_dict):
        try:
            channel = self.kickapi.channel(channel_name)
            if channel:
                out_dict.update(dict(
                    title=channel.username,
                    description=channel.bio,
                    id=channel.id
                ))
                if min_date:
                    out_dict['entries'] = []
                    for video in channel.videos:
                        vd = datetime.strptime(ds := video.start_time if video.start_time else video.created_at, '%Y-%m-%d %H:%M:%S')
                        if vd and (ts := int(vd.timestamp() * 1000)) >= min_date and (not max_date or (max_date >= min_date and ts <= max_date)):
                            out_dict['entries'].append(dict(
                                extractor='kick',
                                chapters=[],
                                uploader_id=channel.id,
                                uploader=channel.username,
                                id=video.uuid,
                                url=video.stream,
                                title=video.title,
                                thumbnail=video.thumbnail.get('src', IMG_NO_THUMB),
                                datepubo=vd,
                                upload_date=ds,
                                duration=int(round(video.duration / 1000)),
                                timestamp=ts,
                                conf=dict(pageurl=f'https://kick.com/{channel.username}/videos/{video.uuid}')
                            ))
            else:
                out_dict.update(dict(_err=404))
        except Exception:
            _LOGGER.error(f'KickAPI error: {traceback.format_exc()}')
            out_dict.update(dict(_err=401))

    def youtube_dl_get_dict(self, current_url, ydl_opts, out_dict):
        try:
            with youtube_dl.YoutubeDL(ydl_opts) as ydl:
                try:
                    _LOGGER.debug(f'YTDL request {current_url} opt={ydl_opts}')
                    playlist_dict = ydl.extract_info(current_url, download=False)
                except Exception:
                    _LOGGER.error(f'YTDLP2: {traceback.format_exc()}')
                    playlist_dict = None
                if playlist_dict:
                    out_dict.update(playlist_dict)
                else:
                    out_dict.update(dict(_err=404))
                return
        except Exception:
            _LOGGER.error(f'YTDLP: {traceback.format_exc()}')
            out_dict.update(dict(_err=401))

    def ffmpeg_get_dict(self, current_url, out_dict):
        try:
            vinf = ffmpeg.probe(current_url)
            out_dict.update(vinf)
        except Exception:
            _LOGGER.error(f'FFP: {traceback.format_exc()}')
            out_dict.update(dict(_err=401))

    async def processPrograms(self, msg, datefrom=0, dateto=33134094791000, comps: list[PlaylistComponent] = [], filter=dict(), userid=None, executor=None):
        try:
            sets = []
            componentdict = dict()
            for comp in comps:
                if not filter or (comp.brand in filter and filter[comp.brand]['sel']):
                    sets.append((comp.brand, comp.sel, comp.filter, comp.title if comp.title else comp.brand))
                    componentdict[comp.brand] = comp
        except (KeyError, AttributeError):
            _LOGGER.error(traceback.format_exc())
            return msg.err(11, MSG_BACKEND_ERROR)
        if sets:
            try:
                youtube = await self.youtubeApiBuild(userid)
                ydl_opts = {
                    'ignoreerrors': True,
                    'quiet': True,
                    'playliststart': 1,
                    'playlistend': 100,
                    'extract_flat': True
                }
                programs = dict()
                localtz = datetime.now(timezone.utc).astimezone().tzinfo
                sta = msg.init_send_status_with_ping(ss=[])
                setidx = 0
                while True:
                    if len(sets) <= setidx:
                        break
                    set, ordered, filters, title = sets[setidx]
                    setidx += 1
                    startFrom = 1
                    n_items_old = 0
                    while startFrom:
                        ydl_opts['playliststart'] = startFrom
                        ydl_opts['playlistend'] = startFrom + 99
                        current_url = MessageProcessor.programsUrl(set)
                        playlist_dict = dict()
                        cont_ok = False
                        cont_n = 0
                        while not cont_ok and cont_n < 3:
                            cont_ok = True
                            cont_n += 1
                            self.record_status(sta, f'\U0001F194 Set {title} [{startFrom}]...', 'ss')
                            _LOGGER.debug(f"Set = {set} url = {current_url} startFrom = {startFrom} ({cont_n}/3)")
                            try:
                                if set[0] == '>':
                                    await executor(self.ffmpeg_get_dict, current_url, playlist_dict)
                                    if '_err' not in playlist_dict:
                                        datepubo = datetime.now()
                                        datepub = datepubo.strftime('%Y-%m-%d %H:%M:%S.%f')
                                        try:
                                            aut = playlist_dict['format']['tags']['artist']
                                        except Exception:
                                            aut = None
                                        try:
                                            pih = playlist_dict['format']['format_name']
                                        except Exception:
                                            pih = None
                                        conf = dict(extractor='ffmpeg',
                                                    chapters=None,
                                                    playhint=pih,
                                                    userid=aut,
                                                    author=aut)
                                        pr = PlaylistItem(
                                            link=current_url,
                                            title=current_url,
                                            datepub=datepubo,
                                            dur=0,
                                            conf=conf,
                                            uid=current_url,
                                            img=IMG_NO_THUMB,
                                            playlisti=componentdict[set].playlisti,
                                            componenti=componentdict[set].rowid
                                        )
                                        try:
                                            pr.title = playlist_dict['format']['tags']['title']
                                        except Exception:
                                            pass
                                        try:
                                            for s in playlist_dict['streams']:
                                                if 'duration' in s and (nd := float(s['duration'])) > pr.dur:
                                                    pr.dur = nd
                                            pr.dur = int(round(pr.dur))
                                        except Exception:
                                            pass
                                        programs[current_url] = pr
                                        startFrom = 0
                                        _LOGGER.debug("Added [%s] = %s" % (pr.uid, str(pr)))
                                        self.record_status(sta, f'\U00002795 Added {pr.title} [{datepub}]', 'ss')
                                    else:
                                        self.record_status(sta, f'\U000026A0 Error {playlist_dict["_err"]}: ffmpeg', 'ss')
                                        cont_ok = False
                                        if cont_n >= 3:
                                            startFrom = 0
                                else:
                                    if set[0] == '-':
                                        await executor(self.kick_get_channel_dict, current_url, datefrom, dateto, playlist_dict)
                                    else:
                                        await executor(self.youtube_dl_get_dict, current_url, ydl_opts, playlist_dict)
                                    # self.youtube_dl_get_dict(current_url, ydl_opts, playlist_dict)
                                    if '_err' not in playlist_dict:
                                        if set[0] == '&' or 'entries' not in playlist_dict:
                                            startFrom = 0
                                            try:
                                                playlist_dict['entries'] = [dict(**playlist_dict)]
                                            except Exception:
                                                _LOGGER.error(traceback.format_exc())
                                        if 'entries' in playlist_dict and playlist_dict['entries']:
                                            secadd = 86000
                                            for video in playlist_dict['entries']:
                                                video_priv = dict()
                                                if not video:
                                                    startFrom = 0
                                                    break
                                                try:
                                                    if set[0] == '%':
                                                        current_url = video['url']
                                                        if 'thumbnail' not in video:
                                                            video['thumbnail'] = IMG_NO_THUMB
                                                        if set.find('twitch.tv') >= 0:
                                                            if 'uploader' not in video:
                                                                mo = re.search(r'twitch.tv/([^/]+)', set)
                                                                if mo:
                                                                    video['uploader_id'] = video['uploader'] = mo.group(1)
                                                            vex = None
                                                            if 'extractor' in video and (vex := video['extractor']) == 'twitch:stream':
                                                                current_url = video['url'] = set[1:]
                                                                video['id'] = video['uploader_id']
                                                            elif vex == 'twitch:vod':
                                                                current_url = video['url'] = set[1:]
                                                                video['id'] = video['id'][1:]
                                                            elif video['id'][0] == 'v':
                                                                video['id'] = video['id'][1:]
                                                            if 'timestamp' not in video:
                                                                mo = re.search(r'_([0-9]{7,})/+thumb', video["thumbnail"])
                                                                if mo:
                                                                    tsi = int(mo.group(1))
                                                                    nowtsi = int(datetime.now().timestamp())
                                                                    tsi5y = 86400 * 365 * 5
                                                                    if tsi >= nowtsi - tsi5y and tsi <= nowtsi + tsi5y:
                                                                        try:
                                                                            datetime.fromtimestamp(tsi)
                                                                            video['timestamp'] = tsi
                                                                        except Exception:
                                                                            pass
                                                            if 'timestamp' not in video:
                                                                _LOGGER.debug("Twitch thumb does not match " + video["thumbnail"])
                                                                oldvideo = video
                                                                video = dict()
                                                                await executor(self.youtube_dl_get_dict, current_url, ydl_opts, video)
                                                                if '_err' in video:
                                                                    video = oldvideo
                                                                else:
                                                                    video['url'] = oldvideo['url']
                                                                    video['id'] = oldvideo['id']
                                                                video_priv = video
                                                                if 'thumbnail' not in video:
                                                                    video['thumbnail'] = IMG_NO_THUMB
                                                            if 'duration' not in video:
                                                                video['duration'] = 0
                                                            if 'timestamp' in video:
                                                                datepubo = datepubo_conf = datetime.fromtimestamp(int(video['timestamp']))
                                                            else:
                                                                datepubo = datepubo_conf = datetime.now() - timedelta(seconds=min(video['duration'], 300))
                                                            video['upload_date'] = datepubo.strftime('%Y-%m-%d %H:%M:%S.%f')
                                                            video['thumbnail'] = re.sub(r'[0-9]+x[0-9]+\.jpg', '0x0.jpg', video['thumbnail'])
                                                        else:
                                                            if 'timestamp' not in video or 'thumbnail' not in video or not video['timestamp'] or not video['thumbnail']:
                                                                oldvideo = video
                                                                video = dict()
                                                                await executor(self.youtube_dl_get_dict, current_url, ydl_opts, video)
                                                                if 'title' not in video or not video['title']:
                                                                    video['title'] = oldvideo.get('title', 'N/A')
                                                                if 'thumbnail' not in video or not video['thumbnail']:
                                                                    video['thumbnail'] = oldvideo.get('thumbnail', IMG_NO_THUMB)
                                                                if 'timestamp' not in video or not video['timestamp']:
                                                                    video['timestamp'] = oldvideo.get('timestamp', None)
                                                                video_priv = video
                                                            if 'timestamp' in video and video['timestamp']:
                                                                datepubo = datepubo_conf = datetime.fromtimestamp(int(video['timestamp']))
                                                                video['upload_date'] = datepubo.strftime('%Y-%m-%d %H:%M:%S.%f')
                                                            elif 'upload_date' in video and video['upload_date']:
                                                                datepubo = datepubo_conf = datetime.strptime(video['upload_date'], '%Y%m%d')
                                                            else:
                                                                datepubo = datepubo_conf = datetime.now()
                                                            if 'thumbnail' not in video or not video['thumbnail']:
                                                                video['thumbnail'] = IMG_NO_THUMB
                                                            if 'id' not in video or not video['id']:
                                                                video['id'] = video['url']
                                                            if 'duration' not in video or not video['duration']:
                                                                video['duration'] = 0
                                                                vinf = dict()
                                                                await executor(self.ffmpeg_get_dict, current_url, vinf)
                                                                try:
                                                                    for s in vinf['streams']:
                                                                        if 'duration' in s and (nd := float(s['duration'])) > video['duration']:
                                                                            video['duration'] = nd
                                                                    video['duration'] = int(round(video['duration']))
                                                                except Exception:
                                                                    pass
                                                                if 'uploader' not in video:
                                                                    try:
                                                                        video['uploader'] = vinf['format']['tags']['artist']
                                                                    except Exception:
                                                                        pass
                                                                try:
                                                                    video['playhint'] = vinf['format']['format_name']
                                                                except Exception:
                                                                    pass
                                                            video['upload_date'] = datepubo.strftime('%Y-%m-%d %H:%M:%S.%f')
                                                    elif set[0] == '-':
                                                        datepubo = datepubo_conf = video['datepubo']
                                                        video_priv = video
                                                        startFrom = 0
                                                        current_url = video['url']
                                                    else:
                                                        if video['id'].startswith('PL') and video['url'].find('playlist?list=PL') > 0:
                                                            if self.video_is_not_filtered_out(video, filters):
                                                                sets.append((video['id'], ordered, dict(), video['title']))
                                                            continue
                                                        current_url = f"http://www.youtube.com/watch?v={video['id']}&src=plsmanager"
                                                        if youtube:
                                                            try:
                                                                req = youtube.videos().list(part="snippet,contentDetails", id=video['id'])
                                                                resp = req.execute()
                                                                _LOGGER.debug(f'Using apikey: resp is {resp}')
                                                                if 'items' in resp and resp['items']:
                                                                    base = resp['items'][0]
                                                                    if 'snippet' in base and 'contentDetails' in base:
                                                                        cdt = base['contentDetails']
                                                                        base = base['snippet']
                                                                        if 'publishedAt' in base and 'thumbnails' in base and 'duration' in cdt:
                                                                            datepubo = datepubo_conf = datetime.strptime(base['publishedAt'], "%Y-%m-%dT%H:%M:%S%z").astimezone(localtz)
                                                                            if 'liveBroadcastContent' in base and base['liveBroadcastContent'] == 'upcoming':
                                                                                try:
                                                                                    req = youtube.videos().list(part="liveStreamingDetails", id=video['id'])
                                                                                    resp2 = req.execute()
                                                                                    datepubo = datetime.strptime(resp2['items'][0]['liveStreamingDetails']['scheduledStartTime'], "%Y-%m-%dT%H:%M:%S%z").astimezone(localtz)
                                                                                except Exception:
                                                                                    pass
                                                                            video['upload_date'] = datepubo.strftime('%Y-%m-%d %H:%M:%S.%f')
                                                                            ths = ['maxres', 'standard', 'medium', 'default']
                                                                            video['duration'] = 0 if not cdt['duration'] else parse_isoduration(cdt['duration'])
                                                                            video['uploader'] = base.get('channelTitle')
                                                                            video['uploader_id'] = base.get('channelId')
                                                                            video['description'] = base.get('description')
                                                                            video['title'] = base.get('title', video['title'])
                                                                            thumb = ''
                                                                            for x in ths:
                                                                                if x in base['thumbnails']:
                                                                                    thumb += ('|' if thumb else '') + base['thumbnails'][x]['url']
                                                                            video['thumbnail'] = thumb if thumb else IMG_NO_THUMB
                                                            except Exception:
                                                                _LOGGER.error(f'APIKEY ERROR {traceback.format_exc()}')
                                                        if 'upload_date' not in video:
                                                            video = dict()
                                                            await executor(self.youtube_dl_get_dict, current_url, ydl_opts, video)
                                                            video_priv = video
                                                            datepubo_conf = datetime.strptime(video['upload_date'], '%Y%m%d')
                                                            datepubo = datetime.strptime(video['upload_date'] + ' 00:00:01', '%Y%m%d %H:%M:%S')
                                                            datepubo = datepubo + timedelta(seconds=secadd)
                                                            secadd -= 1
                                                    _LOGGER.debug("Found [%s] = %s | %s | %s" % (video.get('id'),
                                                                                                 video.get('title'),
                                                                                                 video.get('upload_date'),
                                                                                                 video.get('duration')))
                                                    self.record_status(sta, f'\U0001F50D Found {video.get("title")} [{video.get("upload_date")}]', 'ss')
                                                    # datepubi = int(datepubo.timestamp() * 1000)
                                                    datepubi_conf = int(datepubo_conf.timestamp() * 1000)
                                                    if datepubi_conf >= datefrom:
                                                        if datepubi_conf <= dateto or dateto < datefrom:
                                                            if video['id'] not in programs and self.video_is_not_filtered_out(video, filters):
                                                                datepub = datepubo.strftime('%Y-%m-%d %H:%M:%S.%f')
                                                                extr = video.get('extractor')
                                                                if not extr:
                                                                    extr = playlist_dict.get('extractor')
                                                                if not video_priv and (extr.find('youtube') < 0 or 'description' not in video or not video['description'] or re.search(r'(\d{0,2}:?\d{1,2}:\d{2})', video['description'])):
                                                                    await executor(self.youtube_dl_get_dict, current_url, ydl_opts, video_priv)
                                                                conf = dict(extractor=extr,
                                                                            playhint=video.get('playhint'),
                                                                            chapters=video_priv.get('chapters'),
                                                                            userid=video.get('uploader_id'),
                                                                            author=video.get('uploader'),
                                                                            **video.get('conf', dict()))
                                                                pr = PlaylistItem(
                                                                    link=current_url,
                                                                    title=video['title'],
                                                                    componenti=componentdict[set].rowid,
                                                                    datepub=datepubo,
                                                                    dur=video['duration'],
                                                                    conf=conf,
                                                                    uid=video['id'],
                                                                    img=video['thumbnail'],
                                                                    playlisti=componentdict[set].playlisti
                                                                )
                                                                n_items_old = 0
                                                                programs[video['id']] = pr
                                                                _LOGGER.debug("Added [%s] = %s" % (pr.uid, str(pr)))
                                                                self.record_status(sta, f'\U00002795 Added {video.get("title")} [{datepub}]', 'ss')
                                                    elif ordered:
                                                        n_items_old += 1
                                                        if n_items_old >= 5:
                                                            startFrom = 0
                                                            break
                                                except Exception as ex:
                                                    self.record_status(sta, f'\U000026A0 Error 0: {repr(ex)}', 'ss')
                                                    _LOGGER.error(f'YTDLPM0 {traceback.format_exc()}')
                                            if startFrom:
                                                startFrom += 100
                                        else:
                                            startFrom = 0
                                    else:
                                        startFrom = 0
                            except Exception as ex:
                                self.record_status(sta, f'\U000026A0 Error 1 [{cont_n}/3]: {repr(ex)}', 'ss')
                                _LOGGER.error(f'YTDLPM1 {cont_n}/3 {traceback.format_exc()}')
                                cont_ok = False
                                if cont_n >= 3:
                                    startFrom = 0
                if not len(programs):
                    self.record_status(sta, f'\U000026A0 {MSG_NO_VIDEOS}', 'ss')
                    return msg.err(RV_NO_VIDEOS, MSG_NO_VIDEOS)
                else:
                    programs = list(programs.values())
                    programs.sort(key=lambda item: item.datepub)
                    return msg.ok(items=programs)
            except Exception:
                _LOGGER.error(traceback.format_exc())
                return msg.err(11, MSG_BACKEND_ERROR)
        else:
            return msg.err(16, MSG_YT_INVALID_PLAYLIST)

    async def getResponse(self, msg, userid, executor):
        if msg.c(CMD_YT_PLAYLISTCHECK):
            return await self.processPlaylistCheck(msg, userid, executor)
        else:
            return None
