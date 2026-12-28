"""media/service business operations and HTTP handlers. State is application-scoped."""
import json
import os
from pathlib import Path
import re
from contextlib import ExitStack
import shutil
import sqlite3
import subprocess
import sleepy_app.common.responses as u
from flask import Response, redirect, request, send_from_directory
from sleepy_app.media.lipsync import LipSync
from sleepy_app.media.calibration import Calibration, Conflict, MAX_BODY, plain_lyrics
from sleepy_app.media.recording_cues import calibrated_lyrics
from sleepy_app.media.lyrics import MAX_LYRICS_BYTES, normalize_lyrics
from werkzeug.utils import secure_filename
import uuid


def _without_version(tracks, group, filename):
    """Validate the displayed group and remove one recording, retaining its queue slot."""
    original = next((t for t in tracks if t['filename'] == group and not t.get('versionOf')), None)
    versions = [t for t in tracks if t.get('versionOf') == group]
    # A stale confirmation must never remove the last recording or an unrelated song.
    if not original or not versions:
        raise ValueError('music group changed, refresh the playlist')
    if filename != group:
        target = next((t for t in versions if t['filename'] == filename), None)
        if not target:
            raise ValueError('music version not in group, refresh the playlist')
        return [t for t in tracks if t is not target], None

    # Replace the original in place, even when playlists were reordered and the
    # promoted version appears before it. Its media files retain their own names.
    first = versions[0]
    promoted = dict(first)
    del promoted['versionOf']
    # Old tabs can still try to delete this as an alternate by filename only.
    promoted['_promotedVersion'] = True
    remaining = []
    for track in tracks:
        if track is first:
            continue
        if track is original:
            track = promoted
        elif track.get('versionOf') == group:
            track = {**track, 'versionOf': promoted['filename']}
        remaining.append(track)
    return remaining, promoted['filename']


class MediaService:
    def __init__(self, runtime):
        self.runtime = runtime
        self.lipsync = LipSync(runtime.MUSIC_DIR, runtime.d.filename)
        self.calibration = Calibration(self.lipsync)

    def serve_image(self, filename):
        """提供博客项目/时光机图片"""
        if filename.startswith('projects/'):
            # Preserve the known legacy filename; other paths keep their exact case.
            filename = {'projects/jxj.JPG': 'projects/jxj.jpg'}.get(filename, filename)
            target = self.runtime.blog_service._blog_image_path('/images/' + filename)
            if not target:
                return self.runtime.common_security.reterr(code='not found', message='image not found'), 404
            response = redirect(target, code=302)
            response.headers['Cache-Control'] = 'public, max-age=300'
            return response
        # Local image copies have been retired; only legacy project redirects remain.
        return self.runtime.common_security.reterr(code='not found', message='image not found'), 404


    def music_list(self):
        """获取音乐文件列表（含 hasLyrics：是否有配对的 .lrc 歌词）"""
        self.runtime.d.load()
        music_files = self.runtime.d.data.get('music_files', [])
        response = u.format_dict({'success': True, 'music': self._music_items(music_files)})
        response.cache_control.no_store = True
        return response

    def _music_items(self, music_files):
        result = []
        metadata = self.lipsync.metadata()
        versions_by_name = self.calibration.versions(metadata)
        for m in music_files:
            item = dict(m)
            item.pop('_promotedVersion', None)
            item.pop('_calibrationSource', None)
            fname = os.path.basename(m.get('filename', ''))
            item['hasLyrics'] = bool(fname) and os.path.isfile(os.path.join(self.runtime.MUSIC_DIR, fname + '.lrc'))
            item['lipSyncVersion'], item['durationSeconds'] = metadata.get(fname, (None, None))
            if fname in versions_by_name:
                item['lyricsVersion'] = item['lipSyncVersion'] = versions_by_name[fname]
            item['hasLipSync'] = fname in metadata
            cover_name = os.path.basename(m.get('cover', ''))
            item['coverVersion'] = self._cover_version(cover_name)
            item['hasCover'] = item['coverVersion'] is not None
            item['coverUrl'] = f'/music/cover/{fname}' if item['hasCover'] else None
            item.pop('_performanceCovers', None)
            result.append(item)
        return result

    def music_stream(self, filename):
        """流媒体播放音乐文件"""
        # 安全检查：防止目录遍历
        safe_name = os.path.basename(filename)
        file_path = os.path.join(self.runtime.MUSIC_DIR, safe_name)

        if not os.path.isfile(file_path):
            return self.runtime.common_security.reterr(code='not found', message=f'music file not found: {safe_name}')

        ext = os.path.splitext(safe_name)[1].lower()
        mimetype_map = {
            '.mp3': 'audio/mpeg',
            '.wav': 'audio/wav',
            '.ogg': 'audio/ogg',
            '.flac': 'audio/flac',
            '.m4a': 'audio/mp4',
            '.aac': 'audio/aac',
        }
        mimetype = mimetype_map.get(ext, 'application/octet-stream')

        return send_from_directory(self.runtime.MUSIC_DIR, safe_name, mimetype=mimetype, conditional=True)


    def music_lipsync(self, filename):
        """Serve one frame per byte at 24 Hz. Public reads cannot start analysis."""
        row = self.lipsync.read(filename)
        if row:
            active = self.calibration.read(filename, row[0])
            if active:
                row = active[0], active[2]
        version = request.args.get('v')
        if row is None or (version is not None and version != row[0]):
            return Response(status=404, headers={'Cache-Control': 'no-store'})
        response = Response(row[1], mimetype='application/octet-stream')
        if version:
            response.headers['Cache-Control'] = 'public, max-age=31536000, immutable'
            response.set_etag(version)
            response.make_conditional(request)
        else:
            response.headers['Cache-Control'] = 'no-store'
        return response


    def music_lyrics(self, filename):
        """获取音乐的 LRC 歌词（纯文本）；无配对 .lrc 则 not found（前端据此判定纯音乐）"""
        safe_name = os.path.basename(filename)
        lrc_name = safe_name + '.lrc'
        if not os.path.isfile(os.path.join(self.runtime.MUSIC_DIR, lrc_name)):
            return self.runtime.common_security.reterr(code='not found', message=f'lyrics not found: {safe_name}')
        active = self.calibration.read(safe_name)
        version = request.args.get('v')
        if version is not None and (not active or version != active[0]):
            return Response(status=404, headers={'Cache-Control': 'no-store'})
        calibrated = active[1] if active else calibrated_lyrics(safe_name, self.runtime.MUSIC_DIR, self.lipsync)
        if calibrated is not None:
            if not version or request.args.get('performance') != '1':
                calibrated = plain_lyrics(calibrated)
            response = Response(calibrated, mimetype='text/plain')
            response.cache_control.no_cache = True
            response.add_etag()
            return response.make_conditional(request)
        return send_from_directory(self.runtime.MUSIC_DIR, lrc_name, mimetype='text/plain', conditional=True)


    def music_calibration(self):
        """Private pull API. Never send the admin credential to the download URLs."""
        auth_err = self.runtime.common_security.require_admin()
        if auth_err:
            return auth_err
        try:
            if not request.is_json or (request.content_length or 0) > MAX_BODY:
                raise ValueError('expected a bounded JSON object')
            raw = request.stream.read(MAX_BODY + 1)
            if len(raw) > MAX_BODY:
                raise ValueError('calibration payload too large')
            try:
                body = json.loads(raw)
            except (ValueError, RecursionError) as exc:
                raise ValueError('invalid JSON') from exc
            if not isinstance(body, dict):
                raise ValueError('expected a JSON object')
            result = self.calibration.dispatch(body)
        except Conflict as exc:
            return self.runtime.common_security.reterr(code='conflict', message=str(exc))
        except (UnicodeError, ValueError) as exc:
            return self.runtime.common_security.reterr(code='bad request', message=str(exc))
        except (OSError, sqlite3.Error) as exc:
            u.warning(f'Music calibration unavailable: {exc}')
            return self.runtime.common_security.reterr(code='server error', message='calibration unavailable')
        return u.format_dict({'success': True, **result})


    def _cover_version(self, name):
        if not name:
            return None
        try:
            return os.stat(os.path.join(self.runtime.MUSIC_DIR, os.path.basename(name))).st_mtime_ns
        except FileNotFoundError:
            return None

    def save_music_cover(self, cover_file, music_filename, *, replacing=False):
        """A replacement gets its own name until the playlist update commits."""
        ext = os.path.splitext(cover_file.filename or '')[1].lower()
        if ext not in self.runtime.ALLOWED_COVER_EXTENSIONS:
            raise ValueError(
                f'unsupported cover type: {ext}. Allowed: {", ".join(sorted(self.runtime.ALLOWED_COVER_EXTENSIONS))}'
            )
        payload = cover_file.read(self.runtime.MAX_COVER_BYTES + 1)
        if len(payload) > self.runtime.MAX_COVER_BYTES:
            raise ValueError('cover image exceeds the 5 MB limit')
        if not payload:
            raise ValueError('cover image is empty')
        safe_music_name = os.path.basename(music_filename)
        tag = '-' + uuid.uuid4().hex if replacing else ''
        cover_name = f'{safe_music_name}.cover{tag}{ext}'
        path = Path(self.runtime.MUSIC_DIR, cover_name)
        with path.open('xb') as target:
            try:
                target.write(payload)
            except OSError:
                target.close()
                path.unlink(missing_ok=True)
                raise
        return cover_name


    def _remove_cover(self, filename, name):
        # Never delete a shared legacy asset or another recording's image.
        if not name:
            return
        stem, ext = os.path.splitext(name)
        if ext.lower() not in self.runtime.ALLOWED_COVER_EXTENSIONS:
            return
        if not re.fullmatch(re.escape(filename) + r'\.cover(?:-[0-9a-f]{32})?', stem):
            return
        try:
            Path(self.runtime.MUSIC_DIR, name).unlink(missing_ok=True)
        except OSError as exc:
            u.warning(f'Could not clean up an unused music cover: {exc}')

    def remove_music_cover_files(self, music_filename):
        """Clean up the initial cover and all replacements on song removal."""
        prefix = f'{os.path.basename(music_filename)}.cover'
        for name in os.listdir(self.runtime.MUSIC_DIR):
            if name.startswith(prefix):
                self._remove_cover(music_filename, name)


    def music_cover(self, filename):
        """Serve the configured cover for one music file."""
        safe_name = os.path.basename(filename)
        self.runtime.d.load()
        entry = next((m for m in self.runtime.d.data.get('music_files', []) if m.get('filename') == safe_name), None)
        if 'performanceId' in request.args:
            return Response(status=404)
        name = entry.get('cover') if entry else None
        cover_name = os.path.basename(name or '')
        if not cover_name or not os.path.isfile(os.path.join(self.runtime.MUSIC_DIR, cover_name)):
            missing = self.runtime.common_security.reterr(code='not found', message=f'cover not found: {safe_name}')
            return missing
        return send_from_directory(self.runtime.MUSIC_DIR, cover_name, conditional=True)


    def music_cover_upload(self):
        """Add or replace the cover of an existing music file."""
        auth_err = self.runtime.common_security.require_admin()
        if auth_err:
            return auth_err
        form = request.form
        safe_name = form.get('filename', '')
        if ('groupFilename' in form or 'performanceId' in form or not safe_name
                or len(form.getlist('filename')) != 1 or any(c in safe_name for c in '/\\:\0')):
            return self.runtime.common_security.reterr(code='bad request', message='invalid filename')
        cover_file = request.files.get('cover')
        if not cover_file or not cover_file.filename:
            return self.runtime.common_security.reterr(code='bad request', message='cover is required')

        with self.runtime.write_lock:
            self.runtime.d.load()
            music_files = self.runtime.d.data.get('music_files', [])
            entry = next((m for m in music_files if m.get('filename') == safe_name), None)
            if entry is None:
                return self.runtime.common_security.reterr(code='not found', message=f'music file not found in list: {safe_name}')
            try:
                cover_name = self.save_music_cover(cover_file, safe_name, replacing=True)
            except ValueError as exc:
                return self.runtime.common_security.reterr(code='bad request', message=str(exc))
            except Exception as exc:
                u.error(f'Cover save failed: {exc}')
                return self.runtime.common_security.reterr(code='server error', message='failed to save cover')
            updated = dict(entry)
            previous = entry.get('cover')
            updated['cover'] = cover_name
            url = f'/music/cover/{safe_name}'
            try:
                stamp = os.stat(os.path.join(self.runtime.MUSIC_DIR, cover_name)).st_mtime_ns
                self.runtime.d.dset('music_files', [updated if m is entry else m for m in music_files])
            except OSError as exc:
                self._remove_cover(safe_name, cover_name)
                u.error(f'Cover metadata update failed: {exc}')
                return self.runtime.common_security.reterr(code='server error', message='failed to save cover')
            self._remove_cover(safe_name, previous)

        return u.format_dict({
            'success': True,
            'code': 'OK',
            'filename': safe_name,
            'hasCover': True,
            'coverUrl': url,
            'coverVersion': stamp,
        })


    @staticmethod
    def _validate_replacement(path):
        """Decode before discarding a good recording. Keep the decoder outside the playlist lock."""
        import imageio_ffmpeg
        from sleepy_app.media.mouth_track import FPS, MAX_FRAMES

        maximum = MAX_FRAMES // FPS
        fmt = 'mov' if path.suffix == '.m4a' else path.suffix[1:]
        result = subprocess.run([
            imageio_ffmpeg.get_ffmpeg_exe(), '-nostdin', '-loglevel', 'error',
            '-xerror', '-abort_on', 'empty_output', '-max_alloc', str(32 << 20),
            '-threads', '1', '-filter_threads', '1', '-protocol_whitelist', 'file',
            '-format_whitelist', fmt, '-i', str(path), '-map', '0:a:0',
            '-t', str(maximum + 1), '-progress', 'pipe:1', '-f', 'null', '-',
        ], stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=45)
        durations = re.findall(rb'^out_time_us=(\d+)', result.stdout, re.M)
        return (result.returncode == 0 and bool(durations)
                and 0 < int(durations[-1]) <= maximum * 1_000_000)

    @staticmethod
    def _discard_music_file(path):
        try:
            path.unlink(missing_ok=True)
        except OSError as exc:
            u.warning(f'Could not clean up unused music file: {exc}')

    def music_replace(self):
        """Replace one recording without removing its playlist slot or sibling versions."""
        error = self.runtime.common_security.reterr
        denied = self.runtime.common_security.require_admin()
        if denied:
            return denied
        form, files = request.form, request.files
        if (set(form) != {'filename', 'groupFilename'} or any(len(form.getlist(k)) != 1 for k in form)
                or 'file' not in files or set(files) - {'file', 'lyrics'}
                or any(len(files.getlist(k)) != 1 for k in files)):
            return error(code='bad request', message='expected filename, groupFilename, file and optional lyrics')
        name, group = form['filename'], form['groupFilename']
        if any(not f or f in ('.', '..') or any(c in f for c in '/\\:\0') for f in (name, group)):
            return error(code='bad request', message='invalid recording name')
        audio = files['file']
        ext = Path(audio.filename or '').suffix.lower()
        if ext not in self.runtime.ALLOWED_MUSIC_EXTENSIONS:
            return error(code='invalid audio', message='unsupported audio format')
        lyrics = None
        if 'lyrics' in files:
            sub = files['lyrics']
            try:
                lyrics = normalize_lyrics(sub.filename or '', sub.read(MAX_LYRICS_BYTES + 1))
            except ValueError as exc:
                return error(code='invalid lyrics', message=str(exc))

        root = Path(self.runtime.MUSIC_DIR)
        new = f'music_{uuid.uuid4().hex}{ext}'
        path = root / new
        try:
            with ExitStack() as staged:
                def stage(target):
                    stream = target.open('xb')
                    staged.callback(self._discard_music_file, target)
                    return stream

                with stage(path) as stream:
                    audio.save(stream)
                if not self._validate_replacement(path):
                    return error(code='invalid audio', message='invalid, empty or overlong recording')

                # Only commit against the live target. A second replace, deletion or promotion
                # during upload/validation must never redirect this edit to another recording.
                with self.runtime.write_lock, self.calibration.hold_updates():
                    self.runtime.d.load()
                    tracks = self.runtime.d.data.get('music_files', [])
                    target = next((t for t in tracks if t['filename'] == name), None)
                    if (not target or (target.get('versionOf') or name) != group
                            or not any(t['filename'] == group and not t.get('versionOf') for t in tracks)):
                        return error(code='conflict', message='recording changed, refresh the playlist')
                    updated = {**target, 'filename': new, 'recordingId': target.get('recordingId') or name}
                    updated.pop('_calibrationSource', None)
                    if lyrics is None:
                        lyrics = self.calibration.current_lyrics(name)
                    if lyrics is not None:
                        with stage(root / (new + '.lrc')) as stream:
                            stream.write(lyrics)
                        self.calibration.mark_upload(updated, lyrics)

                    cover = target.get('cover')
                    if cover:
                        old = root / os.path.basename(cover)
                        updated['cover'] = new + '.cover' + old.suffix
                        with old.open('rb') as source, stage(root / updated['cover']) as stream:
                            shutil.copyfileobj(source, stream)

                    revised = [updated if t is target else
                               {**t, 'versionOf': new} if t.get('versionOf') == name else t
                               for t in tracks]
                    response = u.format_dict({'success': True, 'replaced': name, 'filename': new,
                                              'music': self._music_items(revised)})
                    self.runtime.d.dset('music_files', revised)
                    staged.pop_all()
        except (OSError, sqlite3.Error, ImportError, RuntimeError, subprocess.SubprocessError) as exc:
            u.error(f'Music replacement failed: {exc}')
            return error(code='server error', message='could not replace audio')

        # The snapshot already points at the new files. Cleanup is best-effort.
        self.lipsync.wake.set()
        self._discard_music_file(root / name)
        self._discard_music_file(root / (name + '.lrc'))
        self._discard_music_file(root / (name + '.mouth'))
        if cover and not any(t.get('cover') == cover for t in revised):
            self._remove_cover(name, cover)
        self.calibration.forget(name)
        return response

    def music_upload(self):
        """上传音乐文件（需管理员密钥）"""
        auth_err = self.runtime.common_security.require_admin()
        if auth_err:
            return auth_err

        if 'file' not in request.files:
            return self.runtime.common_security.reterr(code='bad request', message='no file in request')

        parent = request.form.get('versionOf', '').strip()
        if parent and not request.form.get('artist', '').strip():
            return self.runtime.common_security.reterr(code='bad request', message='artist is required for a version')
        ai_flag = request.form.get('isAiCover', 'false')
        if ai_flag not in ('true', 'false'):
            return self.runtime.common_security.reterr(code='bad request', message='invalid isAiCover')

        file = request.files['file']
        if file.filename == '' or file.filename is None:
            return self.runtime.common_security.reterr(code='bad request', message='empty filename')

        # 检查扩展名
        ext = os.path.splitext(file.filename)[1].lower()
        if ext not in self.runtime.ALLOWED_MUSIC_EXTENSIONS:
            return self.runtime.common_security.reterr(code='bad request', message=f'unsupported file type: {ext}. Allowed: {", ".join(self.runtime.ALLOWED_MUSIC_EXTENSIONS)}')

        # Validate before persisting anything. Invalid subtitles must not leave
        # an apparently successful instrumental upload behind.
        lyrics = None
        lyrics_file = request.files.get('lyrics')
        if lyrics_file and lyrics_file.filename:
            try:
                lyrics = normalize_lyrics(lyrics_file.filename, lyrics_file.read(MAX_LYRICS_BYTES + 1))
            except ValueError as exc:
                return self.runtime.common_security.reterr(code='invalid lyrics', message=str(exc))

        # 只净化主文件名，防止全中文文件名在净化时丢失扩展名。
        stem = os.path.splitext(os.path.basename(file.filename))[0]
        base = secure_filename(stem) or 'music'
        save_name = f"{base}_{uuid.uuid4().hex[:8]}{ext}"

        try:
            file.save(os.path.join(self.runtime.MUSIC_DIR, save_name))
        except Exception as e:
            u.error(f'Music upload failed: {e}')
            return self.runtime.common_security.reterr(code='server error', message=f'failed to save file: {e}')

        # 从表单获取元数据
        title = request.form.get('title', '').strip() or stem
        artist = request.form.get('artist', '').strip() or 'Unknown'

        cover_name = None
        cover_file = request.files.get('cover')
        if cover_file and cover_file.filename:
            try:
                cover_name = self.save_music_cover(cover_file, save_name)
            except ValueError as exc:
                try:
                    os.remove(os.path.join(self.runtime.MUSIC_DIR, save_name))
                except FileNotFoundError:
                    pass
                return self.runtime.common_security.reterr(code='bad request', message=str(exc))
            except Exception as exc:
                try:
                    os.remove(os.path.join(self.runtime.MUSIC_DIR, save_name))
                except FileNotFoundError:
                    pass
                u.error(f'Cover save failed: {exc}')
                return self.runtime.common_security.reterr(code='server error', message='failed to save cover')

        # 更新 data.json
        with self.runtime.write_lock:
            self.runtime.d.load()
            music_files = self.runtime.d.data.get('music_files', [])
            if parent:
                original = next((m for m in music_files if m['filename'] == parent and not m.get('versionOf')), None)
                duplicate = any((m['filename'] == parent or m.get('versionOf') == parent)
                                and m.get('artist', '').strip().casefold() == artist.casefold() for m in music_files)
                if not original or duplicate:
                    os.remove(os.path.join(self.runtime.MUSIC_DIR, save_name))
                    if cover_name:
                        self.remove_music_cover_files(save_name)
                    return self.runtime.common_security.reterr(code='bad request', message='invalid parent or duplicate singer')
                title = original['title']
            if lyrics is not None:
                path = os.path.join(self.runtime.MUSIC_DIR, save_name)
                try:
                    with open(path + '.lrc', 'wb') as output:
                        output.write(lyrics)
                except OSError as exc:
                    u.error(f'Lyrics save failed: {exc}')
                    for failed in (path + '.lrc', path):
                        try:
                            os.remove(failed)
                        except FileNotFoundError:
                            pass
                        except OSError as cleanup_err:
                            u.error(f'Upload cleanup failed: {cleanup_err}')
                    if cover_name:
                        try:
                            self.remove_music_cover_files(save_name)
                        except OSError as cleanup_err:
                            u.error(f'Cover cleanup failed: {cleanup_err}')
                    return self.runtime.common_security.reterr(code='server error', message='failed to save lyrics')
            new_entry = {
                'filename': save_name,
                'title': title,
                'artist': artist,
                'isAiCover': ai_flag == 'true',
            }
            if parent:
                new_entry['versionOf'] = parent
            if cover_name:
                new_entry['cover'] = cover_name
            self.calibration.mark_upload(new_entry, lyrics)
            # The newest song gets slot 01. Extra recordings retain the
            # existing queue slot and their upload order within the group.
            if parent:
                music_files.append(new_entry)
            else:
                music_files.insert(0, new_entry)
            self.runtime.d.dset('music_files', music_files)

        has_lyrics = lyrics is not None
        self.lipsync.wake.set()
        u.info(f'Music uploaded: {save_name} title="{title}" artist="{artist}" lyrics={has_lyrics}')
        return u.format_dict({
            'success': True,
            'code': 'OK',
            'file': {
                'filename': save_name,
                'title': title,
                'artist': artist,
                'isAiCover': new_entry['isAiCover'],
                'versionOf': parent or None,
                'hasLyrics': has_lyrics,
                'hasLipSync': False,
                'lipSyncVersion': None,
                'hasCover': bool(cover_name),
                'coverUrl': f'/music/cover/{save_name}' if cover_name else None,
                'coverVersion': os.stat(os.path.join(self.runtime.MUSIC_DIR, cover_name)).st_mtime_ns if cover_name else None,
            }
        })


    def music_delete(self):
        """删除单曲或明确选中的一个版本（需管理员密钥）"""
        auth_err = self.runtime.common_security.require_admin()
        if auth_err:
            return auth_err

        try:
            body = request.get_json(force=True)
        except Exception:
            return self.runtime.common_security.reterr(code='bad request', message='invalid JSON body')

        if body is None:
            return self.runtime.common_security.reterr(code='bad request', message='request body is required')

        if not isinstance(body, dict):
            return self.runtime.common_security.reterr(code='bad request', message='expected JSON object')

        if set(body) - {'filename', 'groupFilename', 'single'}:
            return self.runtime.common_security.reterr(code='bad request', message='unsupported deletion fields')
        safe_name = body.get('filename')
        if not isinstance(safe_name, str) or not safe_name:
            return self.runtime.common_security.reterr(code='bad request', message='filename is required')
        if safe_name in ('.', '..') or any(c in safe_name for c in '/\\:\0'):
            return self.runtime.common_security.reterr(code='bad request', message='invalid filename')
        group = body.get('groupFilename')
        if 'groupFilename' in body and (not isinstance(group, str) or not group):
            return self.runtime.common_security.reterr(code='bad request', message='invalid groupFilename')
        if 'single' in body and (body['single'] is not True or group):
            return self.runtime.common_security.reterr(code='bad request', message='invalid single flag')
        file_path = os.path.join(self.runtime.MUSIC_DIR, safe_name)

        promoted = None
        with self.runtime.write_lock:
            self.runtime.d.load()
            music_files = self.runtime.d.data.get('music_files', [])
            if group:
                try:
                    new_list, promoted = _without_version(music_files, group, safe_name)
                except ValueError as exc:
                    return self.runtime.common_security.reterr(code='conflict', message=str(exc))
            else:
                target = next((m for m in music_files if m.get('filename') == safe_name), None)
                if body.get('single'):
                    if not target or target.get('versionOf') or any(m.get('versionOf') == safe_name for m in music_files):
                        return self.runtime.common_security.reterr(code='conflict', message='song changed, refresh the playlist')
                elif target and target.get('_promotedVersion'):
                    return self.runtime.common_security.reterr(code='conflict', message='version promoted, refresh the playlist')
                if any(m.get('versionOf') == safe_name for m in music_files):
                    return self.runtime.common_security.reterr(code='bad request', message='remove alternate versions first')
                new_list = [m for m in music_files if m.get('filename') != safe_name]

            if len(new_list) == len(music_files):
                # Legacy orphan cleanup accepts only an exact audio filename.
                # A case variant on Windows could otherwise delete a listed recording.
                ext = os.path.splitext(safe_name)[1].lower()
                if (ext in self.runtime.ALLOWED_MUSIC_EXTENSIONS and os.path.isfile(file_path)
                        and safe_name in os.listdir(self.runtime.MUSIC_DIR)):
                    os.remove(file_path)
                    u.info(f'Music file deleted (orphan): {safe_name}')
                    return u.format_dict({'success': True, 'code': 'OK', 'deleted': safe_name,
                                          'promoted': None, 'note': 'file was orphaned, removed from disk'})
                return self.runtime.common_security.reterr(code='not found', message=f'music file not found in list: {safe_name}')

            self.runtime.d.dset('music_files', new_list)

        # 删除物理文件
        try:
            os.remove(file_path)
        except FileNotFoundError:
            pass
        except Exception as e:
            u.error(f'Failed to delete music file: {e}')

        # 联动删除配对的 .lrc 歌词
        try:
            os.remove(file_path + '.lrc')
        except FileNotFoundError:
            pass
        except Exception as e:
            u.error(f'Failed to delete lyrics file: {e}')

        self._discard_music_file(Path(file_path + '.mouth'))
        self.remove_music_cover_files(safe_name)
        self.calibration.forget(safe_name)
        self.lipsync.wake.set()

        u.info(f'Music deleted: {safe_name}')
        return u.format_dict({'success': True, 'code': 'OK', 'deleted': safe_name, 'promoted': promoted})


    def music_reorder(self):
        """调整音乐播放顺序（需管理员密钥）：按传入的 filename 顺序重排 data.json 的 music_files"""
        auth_err = self.runtime.common_security.require_admin()
        if auth_err:
            return auth_err

        try:
            body = request.get_json(force=True)
        except Exception:
            return self.runtime.common_security.reterr(code='bad request', message='invalid JSON body')

        if not isinstance(body, dict):
            return self.runtime.common_security.reterr(code='bad request', message='expected JSON object')

        order = body.get('order', [])
        if not isinstance(order, list) or not all(isinstance(name, str) for name in order):
            return self.runtime.common_security.reterr(code='bad request', message='order must be a list of filenames')

        with self.runtime.write_lock:
            self.runtime.d.load()
            music_files = self.runtime.d.data.get('music_files', [])
            by_name = {m.get('filename'): m for m in music_files}
            # 只交换请求中已有的歌曲，保留并发上传的新歌和未列出的版本所在位置。
            selected = dict.fromkeys(name for name in order if name in by_name)
            requested = iter(by_name[name] for name in selected)
            new_list = [next(requested) if m.get('filename') in selected else m for m in music_files]
            self.runtime.d.dset('music_files', new_list)

        u.info(f'Music reordered: {len(new_list)} tracks')
        return u.format_dict({'success': True, 'code': 'OK'})

