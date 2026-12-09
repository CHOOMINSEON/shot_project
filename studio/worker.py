import hashlib
import json
import math
import os
import re
import shutil
import sqlite3
import subprocess
import threading
import time
import wave
import zipfile
from pathlib import Path

import numpy as np

from . import db, timeline, proofreading, script_edit, scene_index, scene_search, guided, exports, conti
from .media import Cancelled, compose_layers, probe, render_piece, run_ffmpeg, speed_up
from .settings import ASR_BEAM, ASR_THREADS, DATA, MODEL_DIR, MODEL_NAME, WINDOW_SECONDS, MAX_OUTPUT_SECONDS

STOP = threading.Event()
MODEL = None
MODEL_ID = None
MODEL_LOCK = threading.Lock()


def asset_path(ident):
    from .storage import asset_file
    return asset_file(DATA, ident)


def atomic_json(path, value):
    tmp = path.with_suffix('.tmp')
    tmp.write_text(json.dumps(value, ensure_ascii=False), encoding='utf-8')
    tmp.replace(path)


def is_cancelled(ident):
    with db.connection() as conn:
        row = conn.execute('SELECT cancel FROM jobs WHERE id=?', (ident,)).fetchone()
    return STOP.is_set() or not row or bool(row['cancel'])


def check_cancel(ident):
    if is_cancelled(ident):
        raise Cancelled()


def update(ident, value, message):
    db.update_job(ident, progress=max(0, min(1, value)), message=message)


MODEL_DEVICE = 'cpu'
# 한국어 철자·띄어쓰기 기준을 잡아 주는 짧은 문맥(인식 결과에 끼워 넣지 않고 모델의 참고용으로만 사용).
KOREAN_CONTEXT = ('편의점 신상 라면 아이스크림 간식 먹방 리뷰입니다. CU, GS25, 세븐일레븐, 이마트24. '
                  '크림브륄레, 캐러멜, 필링, 초콜릿, 단짠단짠. 맛있어요, 쫄깃해요, 바삭해요, 가격은 이천오백 원이에요.')
MODEL_RANK = {'tiny': 0, 'base': 1, 'small': 2, 'medium': 3, 'large-v3': 4}


def transcript_vocabulary(state):
    """인식 단어장: 사용자가 적은 '제품명 · 브랜드 · 자주 쓰는 표현' + 제품 근거로 고른 제품 정보."""
    items = re.split(r'[,，\n]', state.get('vocabulary', '') or '')
    items += [' '.join(x for x in [p.get('name', ''), p.get('brand', ''), p.get('variant', '')] if x)
              for p in state.get('scene_products', []) or []]
    return ', '.join(dict.fromkeys(i.strip() for i in items if i.strip()))[:1000]


def needs_transcript(asset, model, vocabulary, ready=True):
    """아직 인식 전이거나, 더 정확한 모델·바뀐 단어장으로 다시 인식할 수 있으면 True."""
    analysis = asset['analysis']
    if not analysis.get('transcribed'):
        return True
    if not ready:
        return False
    # 어떤 모델로 인식했는지 기록이 없으면(가져온 대본 등) 모델 때문에 다시 인식하지 않는다.
    older = bool(analysis.get('model')) and MODEL_RANK.get(analysis['model'], 1) < MODEL_RANK.get(model, 3)
    return older or (analysis.get('vocabulary', '') or '') != vocabulary


def _open_model(factory, directory):
    """GPU(CUDA)가 쓸 수 있으면 사용하고, 로딩·시험 인식이 실패하면 CPU로 되돌린다.

    STUDIO_DEVICE=cpu 로 강제할 수 있다. CUDA 12 / cuDNN 9 런타임이 없으면 자동으로 CPU를 쓴다.
    """
    global MODEL_DEVICE
    wanted = os.getenv('STUDIO_DEVICE', 'auto').lower()
    if wanted != 'cpu':
        try:
            import ctranslate2
            if ctranslate2.get_cuda_device_count() > 0:
                model = factory(str(directory), device='cuda', compute_type='float16')
                list(model.transcribe(np.zeros(16000, dtype=np.float32), language='ko', vad_filter=False)[0])  # 실제 추론 확인
                MODEL_DEVICE = 'cuda'
                return model
        except Exception:
            pass  # CUDA 라이브러리 누락 등 → CPU
    MODEL_DEVICE = 'cpu'
    return factory(str(directory), device='cpu', compute_type='int8', cpu_threads=ASR_THREADS, num_workers=1)


def load_model(name=None):
    global MODEL, MODEL_ID
    name = name or MODEL_NAME
    if name not in ['tiny', 'base', 'small', 'medium', 'large-v3']:
        raise ValueError('지원하지 않는 음성 인식 모델입니다.')
    directory = DATA / 'models' / f'whisper-{name}'
    if name == 'base' and not (directory / 'model.bin').exists():
        directory = DATA / 'models' / 'whisper'
    with MODEL_LOCK:
        if MODEL is None or MODEL_ID != name:
            if not (directory / 'model.bin').exists():
                raise ValueError('음성 인식 모델이 준비되지 않았습니다. 서버에서 scripts/download_model.py를 실행해 주세요. 공백 분석과 수동 편집은 모델 없이 사용할 수 있습니다.')
            from faster_whisper import WhisperModel
            MODEL = None
            MODEL = _open_model(WhisperModel, directory)
            MODEL_ID = name
        return MODEL


def ingest(ident, payload):
    asset = db.get_asset(payload['asset_id'])
    path = asset_path(asset['id'])
    metadata = probe(path, allow_audio=True)
    check_cancel(ident)
    update(ident, .4, '영상 정보 확인 완료 · 대표 이미지 생성')
    if metadata['has_video']:
        run_ffmpeg(['-protocol_whitelist', 'file,pipe', '-ss', str(min(1, metadata['duration'] / 2)),
                '-i', path, '-frames:v', '1', '-vf', 'scale=240:-2', '-update', '1', DATA / 'assets' / asset['id'] / 'thumbnail.jpg'],
               DATA / 'work' / ident, lambda: is_cancelled(ident))
    with db.connection() as conn:
        conn.execute('BEGIN IMMEDIATE')
        conn.execute('UPDATE assets SET status=?,metadata=? WHERE id=?', ('ready', json.dumps(metadata), asset['id']))
        row = conn.execute('SELECT state,revision FROM projects WHERE id=?', (asset['project_id'],)).fetchone()
        state = json.loads(row['state'])
        # Ingest completion is a versioned edit, never an overwrite of newer user state.
        if metadata['has_video']:
            state['clips'].append({'id': db.uid(), 'asset_id': asset['id'], 'start': 0,
                               'end': math.floor(metadata['duration'] * state.get('fps', 30)) / state.get('fps', 30), 'label': Path(asset['name']).stem,
                               'frame': {'mode': 'fit', 'x': .5, 'y': .5, 'zoom': 1}})
        conn.execute('UPDATE projects SET state=?,revision=revision+1,updated=? WHERE id=?',
                     (json.dumps(state, ensure_ascii=False), time.time(), asset['project_id']))
    return {'asset_id': asset['id'], 'metadata': metadata}


def analyze(ident, payload):
    asset = db.get_asset(payload['asset_id'])
    if asset['status'] != 'ready':
        raise ValueError('원본 영상 검사가 먼저 완료되어야 합니다.')
    if not asset['metadata']['has_audio']:
        raise ValueError('오디오가 없는 영상입니다. 수동 편집을 사용해 주세요.')
    from faster_whisper.vad import VadOptions, get_speech_timestamps
    work = DATA / 'work' / ident
    if payload.get('script_asset_checkpoint'):
        work = work / payload['asset_id']
    work.mkdir(parents=True, exist_ok=True)
    checkpoint = work / 'analysis.json'
    length = asset['metadata']['duration']
    data = json.loads(checkpoint.read_text(encoding='utf-8')) if checkpoint.exists() else {'speech': [], 'words': [], 'peaks': [], 'next': 0}
    # Freeze model identity across resumed windows, including checkpoints from the original base version.
    model_name = data.get('model') or ('base' if data['next'] and data['words'] else payload.get('model', MODEL_NAME))
    model = (load_model() if model_name == MODEL_NAME else load_model(model_name)) if payload.get('transcribe') else None
    if model:
        data['model'] = model_name
    for start in range(int(data['next']), int(np.ceil(length)), WINDOW_SECONDS):
        check_cancel(ident)
        end = min(start + WINDOW_SECONDS, length)
        # One-second context overlaps; retain words by their midpoint to avoid duplicates.
        left, right = max(0, start - 1), min(length, end + 1)
        wav = work / 'audio.wav'
        update(ident, start / length, f'{int(start)} / {int(length)}초 · 오디오 구간 추출')
        run_ffmpeg(['-protocol_whitelist', 'file,pipe', '-ss', str(left), '-i', asset_path(asset['id']),
                    '-t', str(right - left), '-vn', '-ar', '16000', '-ac', '1', '-c:a', 'pcm_s16le', wav],
                   work, lambda: is_cancelled(ident))
        with wave.open(str(wav), 'rb') as audio_file:
            audio = np.frombuffer(audio_file.readframes(audio_file.getnframes()), dtype='<i2').astype(np.float32) / 32768.
        speech = get_speech_timestamps(audio, VadOptions(min_silence_duration_ms=100, speech_pad_ms=0), sampling_rate=16000)
        data['speech'] += [[max(start, left + s['start'] / 16000), min(end, left + s['end'] / 16000)]
                           for s in speech if left + s['start'] / 16000 < end and left + s['end'] / 16000 > start]
        for sec in np.arange(start, end, .25):
            chunk = audio[int((sec - left) * 16000):int(min(right, sec + .25) * 16000 - left * 16000)]
            data['peaks'].append(round(float(np.max(np.abs(chunk))) if len(chunk) else 0., 3))
        if model:
            prompt = (KOREAN_CONTEXT + ' ' + payload.get('vocabulary', ''))[:1000].strip()
            segments, _ = model.transcribe(audio, language='ko', word_timestamps=True, beam_size=ASR_BEAM,
                                          vad_filter=True, initial_prompt=prompt,
                                          hotwords=payload.get('vocabulary', '')[:1000],
                                          condition_on_previous_text=False, hallucination_silence_threshold=1.)
            for segment in segments:
                check_cancel(ident)
                for word in segment.words or []:
                    a, b = float(left + word.start), float(left + word.end)
                    if start <= (a + b) / 2 < end and b > a:
                        data['words'].append({'id': f'w{len(data["words"])}', 'start': a, 'end': min(length, b),
                                              'text': word.word, 'confidence': round(float(word.probability), 4),
                                              'review': bool(word.probability < .85)})
        data['next'] = start + WINDOW_SECONDS
        atomic_json(checkpoint, data)
        wav.unlink(missing_ok=True)
        del audio
    data['speech'] = timeline.merge_intervals(data['speech'])
    data['candidates'] = timeline.cut_candidates(data['speech'], length)
    data['products'] = timeline.product_candidates(data['words'], payload.get('names', []), length) if model else []
    data['transcribed'] = bool(model)
    if model:
        data['vocabulary'] = payload.get('vocabulary', '') or ''
    # A VAD-only re-run must not erase a previously completed transcript.
    if not model:
        for key in ['words', 'products', 'transcribed', 'model']:
            if key in asset['analysis']:
                data[key] = asset['analysis'][key]
    with db.connection() as conn:
        if asset['analysis'].get('silence'):
            data['silence'] = asset['analysis']['silence']
        conn.execute('UPDATE assets SET analysis=? WHERE id=?', (json.dumps(data, ensure_ascii=False), asset['id']))
    return {'asset_id': asset['id'], 'candidates': len(data['candidates']), 'words': len(data['words'])}


AUDIO_RATE = 48000


def join_piece_audio(pieces, lengths, work, cancelled):
    """조각 소리를 타임라인 길이에 맞춰 샘플 단위로 이어 붙인다(원시 PCM).

    조각 MP4를 '-c copy'로 그냥 이으면 조각마다 AAC 앞 여백(1024샘플)과 프레임 올림이 쌓여 소리가 조각당 약 0.03초씩
    늦어진다. 실제 1122 미리보기(37조각)에서 끝부분 목소리가 화면·자막보다 1.13초 늦었다. 각 조각을 풀어서
    '타임라인상 시작~끝' 샘플 수만큼 자르거나 채워 이으면 누적 어긋남이 0이 된다.
    """
    out = Path(work) / 'joined-audio.pcm'
    t = 0.
    with out.open('wb') as joined:
        for piece, length in zip(pieces, lengths):
            raw = Path(piece).with_suffix('.pcm')
            if not raw.exists():
                partial = raw.with_suffix('.partial.pcm')
                run_ffmpeg(['-i', piece, '-vn', '-ac', '2', '-ar', str(AUDIO_RATE), '-f', 's16le', partial], work, cancelled)
                partial.replace(raw)
            samples = round((t + length) * AUDIO_RATE) - round(t * AUDIO_RATE)
            t += length
            data = raw.read_bytes()[:samples * 4]
            joined.write(data + b'\0' * (samples * 4 - len(data)))
    return out


def render(ident, payload):
    state = payload['state']  # Frozen revision; subsequent edits cannot mutate this export.
    preview = payload.get('preview', False)
    groups = timeline.export_groups(state, payload.get('mode', 'full'))
    captions = state.get('captions', {})
    if captions.get('items') and captions.get('signature') != timeline.signature(state):
        raise ValueError('컷이 변경되어 자막 동기화가 필요합니다. 자막을 다시 생성·검토해 주세요.')
    items = captions.get('items', [])
    timeline.validate_captions(items, timeline.duration(state['clips']))
    if not preview:
        if state.get('script_edit') and not state['script_edit'].get('complete'):
            raise ValueError('대본의 빈칸·못 찾은 대사를 먼저 확인해 주세요.')
        proofreading.require_review(items)
    work, target = DATA / 'work' / ident, DATA / 'exports' / ident
    work.mkdir(exist_ok=True)
    target.mkdir(exist_ok=True)
    total = timeline.duration(state['clips'])
    speed = 1. if preview else timeline.output_speed(state)   # 미리보기는 타임라인과 맞도록 원래 속도
    estimate = total * (4_000_000 if not preview else 500_000) * (3 if not preview else 2) + 512 * 1024 * 1024
    if shutil.disk_usage(DATA).free < estimate:
        raise ValueError('대기 중 서버 저장 공간이 줄었습니다. 출력 파일을 정리하거나 저장 공간을 늘린 뒤 재시도해 주세요.')
    elapsed = 0.
    file_list, edit_list, group_ranges = [], [], []
    base = payload['filename']
    for gi, (label, clips) in enumerate(groups, 1):
        pieces = []
        group_start = elapsed
        for clip in clips:
            check_cancel(ident)
            asset = db.get_asset(clip['asset_id'])
            visual = db.get_asset(clip['visual_asset_id']) if clip.get('visual_asset_id') else None
            key = hashlib.sha256(json.dumps([clip, state.get('fps', 30), state.get('quality', 'standard'), preview], sort_keys=True).encode()).hexdigest()
            piece = work / f'{key}.mp4'
            clip_length = clip['end'] - clip['start']
            if not piece.exists():
                partial = work / f'{key}.partial.mp4'
                partial.unlink(missing_ok=True)
                render_piece(asset_path(asset['id']), clip, asset['metadata'], partial, work,
                             state.get('fps', 30), state.get('quality', 'standard'), preview,
                             lambda: is_cancelled(ident),
                             lambda p: update(ident, payload.get('progress_offset', 0) + payload.get('progress_scale', 1) * .88 * (elapsed + p * clip_length) / total,
                                               f'{gi}/{len(groups)} 영상 · 원본 렌더 중'),
                             asset_path(visual['id']) if visual else None, visual['metadata'] if visual else None)
                partial.replace(piece)
            pieces.append(piece)
            edit_list.append({'asset_id': asset['id'], 'source_name': asset['name'], 'label': label,
                              'original_start': clip['start'], 'original_end': clip['end'],
                              'edited_start': elapsed, 'edited_end': elapsed + clip_length, 'frame': clip.get('frame', {}),
                              'visual_asset_id': clip.get('visual_asset_id'), 'visual_source_name': visual['name'] if visual else None,
                              'visual_start': clip.get('visual_start',0),'visual_end':clip.get('visual_end')})
            elapsed += clip_length
        prefix = base if len(groups) == 1 else f'{gi:03}_{base}'
        output = target / f'{prefix}.mp4'
        concat = work / 'concat.txt'
        paths = [p.as_posix().replace("'", "'\\''") for p in pieces]
        concat.write_text(''.join("file '" + path + "'\n" for path in paths), encoding='utf-8')
        audio = join_piece_audio(pieces, [c['end'] - c['start'] for c in clips], work, lambda: is_cancelled(ident))
        run_ffmpeg(['-protocol_whitelist', 'file,pipe', '-f', 'concat', '-safe', '0', '-i', concat,
                    '-f', 's16le', '-ar', '48000', '-ac', '2', '-i', audio, '-map', '0:v:0', '-map', '1:a:0',
                    '-c:v', 'copy', '-c:a', 'aac', '-b:a', '192k', '-shortest', '-movflags', '+faststart', output],
                   work, lambda: is_cancelled(ident))
        audio.unlink(missing_ok=True)
        rendered_info = probe(output)
        if abs(rendered_info['duration'] - (elapsed - group_start)) > .08:
            raise ValueError('렌더 길이가 편집 타임라인과 일치하지 않습니다. 구간 경계를 확인해 주세요.')
        layered = timeline.layers_in(state, group_start, elapsed)
        if layered:
            update(ident, payload.get('progress_offset', 0) + payload.get('progress_scale', 1) * .89, f'레이어 {len(layered)}개 합치는 중')
            for layer in layered:
                source = db.get_asset(layer['asset_id'])
                layer['source'], layer['metadata'] = asset_path(source['id']), source['metadata']
            compose_layers(output, layered, work, state.get('fps', 30), state.get('quality', 'standard'), preview, lambda: is_cancelled(ident))
        if speed != 1:
            update(ident, payload.get('progress_offset', 0) + payload.get('progress_scale', 1) * .9, f'{speed:g}배속 적용 중')
            speed_up(output, speed, work, lambda: is_cancelled(ident), state.get('quality', 'standard'))
        file_list.append({'name': output.name, 'size': output.stat().st_size, 'label': label, 'type': 'video'})
        group_ranges.append({'file': output.name, 'start': group_start, 'end': elapsed, 'label': label})
        if not preview:
            local = timeline.local_captions(items, group_start, elapsed)
            if local or len(groups) == 1:
                subtitle = target / f'{prefix}.srt'
                subtitle.write_text(timeline.srt(timeline.scale_captions(local, speed), (elapsed - group_start) / speed), encoding='utf-8')
                file_list.append({'name': subtitle.name, 'size': subtitle.stat().st_size, 'label': label, 'type': 'subtitle'})
    if not preview:
        manifest = {'revision': payload['revision'], 'timeline_signature': timeline.signature(state), 'mode': payload['mode'],
                    'clips': edit_list, 'speed': speed, 'notice': '캡컷 프로젝트 파일이 아닌 참고·복원용 편집 목록입니다.'}
        # 컷 경계를 다른 편집기로 옮기기 위한 보조 파일(캡컷 직접 가져오기는 미검증 → exports.py 설명 참고)
        for name, content in exports.package(edit_list, group_ranges, state.get('fps', 30), base).items():
            (target / name).write_text(content, encoding='utf-8')
            file_list.append({'name': name, 'size': (target / name).stat().st_size, 'type': 'manifest'})
        atomic_json(target / 'edit-list.json', manifest)
        file_list.append({'name': 'edit-list.json', 'size': (target / 'edit-list.json').stat().st_size, 'type': 'manifest'})
        overlay = guided.overlay_items((state.get('guided') or {}).get('overlays'), state['clips'])
        if overlay:
            # 지시문 '자막·표기'(유료광고 포함·강조 자막·이름 표시)는 말 자막과 섞이지 않게 따로 낸다.
            marks = target / f'{base}_표기.srt'
            marks.write_text(timeline.srt(timeline.scale_captions(overlay, speed), total / speed), encoding='utf-8')
            file_list.append({'name': marks.name, 'size': marks.stat().st_size, 'type': 'subtitle'})
        if len(groups) > 1 and items:
            combined = target / f'{base}_전체연결용.srt'
            combined.write_text(timeline.srt(timeline.scale_captions(items, speed), total / speed), encoding='utf-8')
            file_list.append({'name': combined.name, 'size': combined.stat().st_size, 'type': 'subtitle'})
        update(ident, .93, 'MP4·SRT·편집 목록 ZIP 생성 중')
        archive = target / f'{base}.zip'
        # ZIP_STORED avoids recompressing H.264; file data is copied in fixed-size blocks, including ZIP64.
        with zipfile.ZipFile(archive, 'w', compression=zipfile.ZIP_STORED, allowZip64=True) as zipped:
            for entry in list(file_list):
                with (target / entry['name']).open('rb') as source, zipped.open(entry['name'], 'w', force_zip64=True) as destination:
                    while chunk := source.read(1024 * 1024):
                        check_cancel(ident)
                        destination.write(chunk)
        file_list.append({'name': archive.name, 'size': archive.stat().st_size, 'type': 'archive'})
    return {'files': file_list, 'revision': payload['revision'], 'signature': timeline.signature(state),
            'render_signature': timeline.render_signature(state), 'preview': preview, 'speed': speed}


def auto_cut(ident, payload):
    """Acoustic silence, not speech VAD: keep audible food sounds and music."""
    asset = db.get_asset(payload['asset_id'])
    work = DATA / 'work' / ident
    work.mkdir(exist_ok=True)
    with db.connection() as conn:
        job = conn.execute('SELECT project_id,result FROM jobs WHERE id=?', (ident,)).fetchone()
    result = json.loads(job['result'])
    if not result.get('applied'):
        length = asset['metadata']['duration']
        update(ident, 0, '1/3 · 소리 크기로 무음 구간 찾는 중 · 자막 모델 불필요')
        run_ffmpeg(['-protocol_whitelist', 'file,pipe', '-i', asset_path(asset['id']),
                    '-map', '0:a:0', '-vn', '-af',
                    f"silencedetect=noise={payload['threshold_db']}dB:d={payload['minimum']}",
                    '-f', 'null', '-'], work, lambda: is_cancelled(ident),
                   lambda p: update(ident, p * .3, '1/3 · 무음 구간 찾는 중'), length)
        gaps, start = [], None
        with (work / 'ffmpeg.log').open(encoding='utf-8', errors='replace') as log:
            for line in log:
                match = re.search(r'silence_(start|end):\s*([0-9.eE+-]+)', line)
                if not match:
                    continue
                value = max(0, min(length, float(match[2])))
                if match[1] == 'start':
                    start = value
                elif start is not None:
                    gaps.append([start, value])
                    start = None
        if start is not None:
            gaps.append([start, length])
        candidates = []
        for a, b in gaps:
            a = a + (payload['after'] if a > .001 else 0)
            b = b - (payload['before'] if b < length - .001 else 0)
            if b > a:
                candidates.append({'start': a, 'end': b})
        check_cancel(ident)
        summary=scene_index.build(asset,lambda:check_cancel(ident),lambda v,m:update(ident,.3+v*.1,m))
        visual_protections=scene_index.protected(asset['id'])
        candidates=[{'start':a,'end':b} for c in candidates for a,b in timeline.subtract([c['start'],c['end']],visual_protections)]
        update(ident, .4, '2/3 · 시식·단면·제품 화면 보존 후 무음 삭제')
        with db.connection() as conn:
            conn.execute('BEGIN IMMEDIATE')
            row = conn.execute('SELECT state,revision FROM projects WHERE id=?', (job['project_id'],)).fetchone()
            analysis = {**asset['analysis'],'scenes':summary, 'silence': {'gaps': gaps, 'candidates': candidates,
                        'threshold_db': payload['threshold_db'], 'minimum': payload['minimum']}}
            conn.execute('UPDATE assets SET analysis=? WHERE id=?', (json.dumps(analysis), asset['id']))
            if row['revision'] != payload['revision']:
                raise ValueError('분석 중 편집이 변경되어 자동 컷을 적용하지 않았어요. 최신 편집에서 다시 실행해 주세요.')
            if STOP.is_set() or conn.execute('SELECT cancel FROM jobs WHERE id=?', (ident,)).fetchone()['cancel']:
                raise Cancelled()
            before_state = json.loads(row['state'])
            state = timeline.apply_cuts(json.loads(row['state']), asset['id'], candidates)
            assets={a['id']: db.get_asset(a['id']) for a in conn.execute('SELECT id FROM assets WHERE project_id=?', (job['project_id'],))}
            timeline.validate_state(state,assets)
            if state.get('captions',{}).get('items'):state['captions']=timeline.sync_captions(before_state,state,assets)
            before_length, after_length = timeline.duration(before_state['clips']), timeline.duration(state['clips'])
            if after_length < 1 / state.get('fps', 30):
                raise ValueError('영상 전체가 무음으로 감지되어 원본을 유지했어요. 무음 기준을 더 낮추거나 보존 구간을 지정해 주세요.')
            if len(json.dumps(state, ensure_ascii=False).encode()) > 4 * 1024 * 1024:
                raise ValueError('편집 정보가 너무 커서 자동 컷을 적용하지 않았어요. 원본을 나눠 주세요.')
            revision = row['revision'] + 1
            result = {'applied': True, 'asset_id': asset['id'], 'before_seconds': before_length,
                      'after_seconds': after_length, 'removed_seconds': max(0, before_length - after_length),
                      'candidates': len(candidates),'protected_scenes':len(visual_protections), 'revision': revision,
                      'signature': timeline.signature(state), 'render_signature': timeline.render_signature(state),
                      'preview': True, 'files': []}
            # Save commit + snapshot atomically so a restart cannot apply the cuts twice.
            payload = {**payload, 'before_state': before_state, 'render_state': state}
            conn.execute('UPDATE projects SET state=?,revision=?,updated=? WHERE id=?',
                         (json.dumps(state, ensure_ascii=False), revision, time.time(), job['project_id']))
            conn.execute('UPDATE jobs SET payload=?,result=? WHERE id=?',
                         (json.dumps(payload, ensure_ascii=False), json.dumps(result), ident))
    state = payload['render_state']
    if result['after_seconds'] > MAX_OUTPUT_SECONDS:
        return {**result, 'notice': '자동 컷 적용 완료 · 편집본이 30분을 넘어서 타임라인으로 확인해 주세요. 제품별·컷별 출력이 가능합니다.'}
    # Cut changes invalidate previous caption timing; the silent-cut preview is text-free.
    preview_state = {**state, 'captions': {'items': []}}
    try:
        exported = render(ident, {'state': preview_state, 'revision': result['revision'],
                                 'mode': 'full', 'preview': True, 'filename': '무음_자동편집_미리보기',
                                 'progress_offset': .35, 'progress_scale': .65})
    except Cancelled:
        raise
    except Exception as exc:
        return {**result, 'notice': '자동 컷은 적용됐어요. 미리보기 파일 생성 실패: ' + str(exc)[:500]}
    return {**result, **exported}


def edit_script(ident, payload):
    with db.connection() as conn:
        job=conn.execute('SELECT project_id,result FROM jobs WHERE id=?',(ident,)).fetchone()
    result=json.loads(job['result'])
    if not result.get('applied'):
        with db.connection() as conn:
            raw=conn.execute('SELECT state FROM projects WHERE id=?',(job['project_id'],)).fetchone()
        project_state=json.loads(raw['state'])
        product_info=project_state.get('scene_products',[]) or []
        vocabulary=transcript_vocabulary(project_state)
        for index, asset_id in enumerate(payload['speech_ids']):
            check_cancel(ident)
            asset=db.get_asset(asset_id)
            if needs_transcript(asset,payload['model'],vocabulary,payload.get('speech_ready',False)):
                update(ident,0,f'{index+1}/{len(payload["speech_ids"])} · 실제 대사 인식: {asset["name"]}')
                analyze(ident,{'asset_id':asset_id,'transcribe':True,'model':payload['model'],
                               'script_asset_checkpoint':True,'vocabulary':vocabulary,'names':[p['name'] for p in product_info]})
        check_cancel(ident)
        assets={a:db.get_asset(a) for a in payload['asset_ids']}
        videos=[a for a in assets.values() if a['metadata'].get('has_video',True)]
        for n,asset in enumerate(videos):
            summary=scene_index.build(asset,lambda:check_cancel(ident),lambda v,m:update(ident,.1+.24*(n+v)/len(videos),m))
            with db.connection() as conn:
                analysis={**db.get_asset(asset['id'])['analysis'],'scenes':summary}
                conn.execute('UPDATE assets SET analysis=? WHERE id=?',(json.dumps(analysis,ensure_ascii=False),asset['id']))
            asset['analysis']=analysis
        update(ident,.35,'원문 대사·제품 OCR·의미 기반 장면 검색')
        with db.connection() as conn:
            snapshot=conn.execute('SELECT state,revision FROM projects WHERE id=?',(job['project_id'],)).fetchone()
        if snapshot['revision']!=payload['revision']:
            raise ValueError('대사 분석 중 편집이 변경되어 원본 편집을 유지했어요. 최신 상태에서 다시 실행해 주세요.')
        before=json.loads(snapshot['state'])
        # Matching can scan hours of speech; do CPU work outside SQLite's write lock.
        scenes=scene_search.Search(assets,before.get('scene_products',[]),lambda:check_cancel(ident),payload['brief']['script'])
        state=script_edit.assemble(script_edit.Brief.model_validate(payload['brief']),before,assets,
                                   payload['voice_mode'],check=lambda:check_cancel(ident),scenes=scenes)
        state['script_edit']['speech_skipped']=payload.get('speech_skipped',0)
        check_cancel(ident)
        with db.connection() as conn:
            conn.execute('BEGIN IMMEDIATE')
            row=conn.execute('SELECT state,revision FROM projects WHERE id=?',(job['project_id'],)).fetchone()
            if row['revision']!=payload['revision']:
                raise ValueError('대사 분석 중 편집이 변경되어 원본 편집을 유지했어요. 최신 상태에서 다시 실행해 주세요.')
            if STOP.is_set() or conn.execute('SELECT cancel FROM jobs WHERE id=?',(ident,)).fetchone()['cancel']:
                raise Cancelled()
            result={'applied':bool(state['clips']), **state['script_edit'],'files':[],'preview':True,
                    'matched':sum(r['status']=='matched' for r in state['script_edit']['lines']),
                    'total':len(state['script_edit']['lines'])}
            if not state['clips']:
                return {**result,'notice':'자동 연결할 대사가 없어 기존 편집을 유지했어요. 실제 영상 장면 후보를 확인하고 선택하세요.'}
            if len(json.dumps(state,ensure_ascii=False).encode())>4*1024*1024:
                raise ValueError('편집 정보가 너무 큽니다. 대본·원본을 나눠 주세요.')
            revision=row['revision']+1
            result.update(revision=revision,signature=timeline.signature(state),render_signature=timeline.render_signature(state),
                          before_seconds=timeline.duration(before['clips']),after_seconds=timeline.duration(state['clips']))
            payload={**payload,'before_state':before,'render_state':state}
            conn.execute('UPDATE projects SET state=?,revision=?,updated=? WHERE id=?',(json.dumps(state,ensure_ascii=False),revision,time.time(),job['project_id']))
            conn.execute('UPDATE jobs SET payload=?,result=? WHERE id=?',(json.dumps(payload,ensure_ascii=False),json.dumps(result,ensure_ascii=False),ident))
    try:
        exported=render(ident,{'state':{**payload['render_state'],'captions':{'items':[]}},'revision':result['revision'],
                              'mode':'full','preview':True,'filename':'대본_자동편집_미리보기','progress_offset':.4,'progress_scale':.6})
    except Cancelled:
        raise
    except Exception as exc:
        return {**result,'notice':'대본 컷은 적용됐어요. 미리보기 파일 생성 실패: '+str(exc)[:500]}
    return {**result,**exported}


def find_restarts(ident, videos, clips):
    """편집에 남은 말 근처 목소리 구간을 하나씩 따로 받아 적어 '버벅이며 다시 말한 앞 시도'를 찾는다 → 새로 찾은 개수.

    전체 인식은 반복을 한 번으로 줄여 적는다(1122 원본 121~144초: '먼저, 먼저 CU 소금우유는 / 밀크초콜릿에 소금을 …'
    을 네 번 다시 말했는데 '먼저 수유 소금우유는 밀크초콜릿에 … 필링까지'로 한 번만 적혔다). 구간별 글자는
    analysis['burst_text']에, 찾은 앞 시도는 analysis['restarts']에 저장해 다음 편집·자막에서 다시 쓴다.
    """
    total = 0
    for asset in videos:
        analysis = asset['analysis']
        if not analysis.get('words') or not analysis.get('speech'):
            continue
        spans = [(c['start'], c['end']) for c in clips if c['asset_id'] == asset['id']]
        near = [(a, b) for a, b in analysis['speech'] if b - a >= .2 and any(a < y + 4 and b > x - 1 for x, y in spans)]
        bursts = guided.split_bursts(asset.get('_envelope'), near)   # VAD 한 구간 안의 짧은 멈춤에서도 나눈다
        if not bursts:
            continue
        texts = dict(analysis.get('burst_text') or {})
        words = dict(analysis.get('burst_words') or {})
        todo = [(a, b) for a, b in bursts if f'{a:.2f}' not in texts or f'{a:.2f}' not in words]
        if todo:
            model = load_model(analysis.get('model') if analysis.get('model') in MODEL_RANK else None)
            for n, (a, b) in enumerate(todo):
                check_cancel(ident)
                update(ident, .5 + .05 * n / len(todo), f'다시 말한 곳 찾기 {n + 1}/{len(todo)}')
                raw = subprocess.run(['ffmpeg', '-v', 'error', '-nostdin', '-ss', f'{max(0., a - .1):.3f}', '-i', str(asset_path(asset['id'])),
                                      '-t', f'{b - a + .2:.3f}', '-vn', '-ac', '1', '-ar', '16000', '-f', 's16le', '-'],
                                     capture_output=True, timeout=120, creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0)).stdout
                audio = np.frombuffer(raw[:len(raw) // 2 * 2], '<i2').astype(np.float32) / 32768.
                if not len(audio):
                    continue
                segments, _ = model.transcribe(audio, language='ko', beam_size=ASR_BEAM, vad_filter=False,
                                               condition_on_previous_text=False, word_timestamps=True)
                segments = list(segments)
                texts[f'{a:.2f}'] = ' '.join(seg.text.strip() for seg in segments).strip()
                base = max(0., a - .1)
                words[f'{a:.2f}'] = [[round(base + float(x.start), 3), round(base + float(x.end), 3), x.word]
                                     for seg in segments for x in (seg.words or [])]
        found = guided.find_restarts([{'start': a, 'end': b, 'text': texts.get(f'{a:.2f}', '')} for a, b in bursts])
        for a, b in bursts:   # 한 숨에 같은 단어를 두 번('맛은 맛은'): 앞의 것을 뺀다
            found += guided.word_repeats(words.get(f'{a:.2f}', []))
        old = [tuple(r) for r in analysis.get('restarts') or []]
        new = [r for r in found if r not in old]
        with db.connection() as conn:
            stored = db.get_asset(asset['id'])['analysis']
            stored['burst_text'] = texts
            stored['burst_words'] = words
            stored['restarts'] = sorted(set(old) | set(found))
            conn.execute('UPDATE assets SET analysis=? WHERE id=?', (json.dumps(stored, ensure_ascii=False), asset['id']))
        asset['analysis'] = {**analysis, 'burst_text': texts, 'burst_words': words, 'restarts': sorted(set(old) | set(found))}
        total += len(new)
    return total


def audio_envelope(asset):
    """10ms 단위 음량(dB). 말끝 여유(guided.speech_tail)에 쓴다. 원본별로 한 번만 계산해 저장한다."""
    path = asset_path(asset['id'])
    try:
        stat = path.stat()
    except OSError:
        return None
    cache = DATA / 'assets' / asset['id'] / f'envelope-{stat.st_size}-{int(stat.st_mtime)}.npy'
    try:
        db = np.load(cache)
    except (OSError, ValueError):
        try:
            raw = subprocess.run(['ffmpeg', '-v', 'error', '-nostdin', '-i', str(path), '-vn', '-ac', '1', '-ar', '16000', '-f', 's16le', '-'],
                                 capture_output=True, timeout=1800, creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0)).stdout
        except (OSError, subprocess.SubprocessError):
            return None
        x = np.frombuffer(raw[:len(raw) // 320 * 320], np.int16).astype(np.float32).reshape(-1, 160)
        if not len(x):
            return None
        db = (10 * np.log10((x ** 2).mean(1) + 1)).astype(np.float32)
        try:
            np.save(cache, db)
        except OSError:
            pass
    return {'rate': 100, 'db': db, 'floor': float(np.percentile(db, 10)), 'voice': float(np.percentile(db, 90))}


STAGE_CLOCK = {}


def stage_log(ident, label):
    """어느 단계가 오래 걸리는지 확인할 수 있게 단계별 소요 시간을 timing.log에 남긴다."""
    now = time.time()
    start, last = STAGE_CLOCK.get(ident, (now, now))
    STAGE_CLOCK.clear()
    STAGE_CLOCK[ident] = (start, now)
    try:
        with open(DATA / 'timing.log', 'a', encoding='utf-8') as file:
            file.write(f'{time.strftime("%Y-%m-%d %H:%M:%S")} [{MODEL_DEVICE}] {label}: 이 단계 {now - last:.0f}초 · 누적 {now - start:.0f}초\n')
    except OSError:
        pass


def guided_edit(ident, payload):
    """편집 지침 기반 자동 편집: 전사 → 장면·OCR 인덱스 → 제품 근거 → 규칙 기반 구간 선택 → 미리보기."""
    with db.connection() as conn:
        job = conn.execute('SELECT project_id,result FROM jobs WHERE id=?', (ident,)).fetchone()
    result = json.loads(job['result'])
    if not result.get('applied'):
        with db.connection() as conn:
            raw = conn.execute('SELECT state FROM projects WHERE id=?', (job['project_id'],)).fetchone()
        project_state = json.loads(raw['state'])
        product_info = project_state.get('scene_products', []) or []
        vocabulary = transcript_vocabulary(project_state)
        STAGE_CLOCK.pop(ident, None)
        stage_log(ident, '자동 편집 시작')
        for index, asset_id in enumerate(payload['speech_ids']):
            check_cancel(ident)
            asset = db.get_asset(asset_id)
            if needs_transcript(asset, payload['model'], vocabulary, payload.get('speech_ready', False)):
                update(ident, 0, f'{index + 1}/{len(payload["speech_ids"])} · 실제 발화 인식: {asset["name"]}')
                analyze(ident, {'asset_id': asset_id, 'transcribe': True, 'model': payload['model'], 'script_asset_checkpoint': True,
                                'vocabulary': vocabulary, 'names': [p['name'] for p in product_info]})
        check_cancel(ident)
        assets = {a: db.get_asset(a) for a in payload['asset_ids']}
        audio_sources = set(payload.get('audio_source_ids') or [])
        # 소리만 쓸 영상(또는 오디오 파일)은 장면 선택 대상이 아니라 '입힐 소리' 목록으로 보낸다.
        videos = [a for a in assets.values() if a['metadata'].get('has_video', True) and a['id'] not in audio_sources]
        narration = [a for a in assets.values() if not a['metadata'].get('has_video', True) or a['id'] in audio_sources]
        stage_log(ident, '음성 인식 끝')
        # 빠른 편집: 키프레임만 보고 글자 인식을 생략한다. 말소리 없는 단면·시식 컷은 그대로 찾는다.
        for n, asset in enumerate(videos):
            summary = scene_index.build(asset, lambda: check_cancel(ident), lambda v, m: update(ident, .1 + .24 * (n + v) / len(videos), m),
                                        fast=bool(payload.get('fast')))
            with db.connection() as conn:
                analysis = {**db.get_asset(asset['id'])['analysis'], 'scenes': summary}
                conn.execute('UPDATE assets SET analysis=? WHERE id=?', (json.dumps(analysis, ensure_ascii=False), asset['id']))
            asset['analysis'] = analysis
        stage_log(ident, '화면 분석 끝' + ('(빠른)' if payload.get('fast') else '(정밀)'))
        update(ident, .36, '제품 근거(OCR·참고 이미지·연속성) 계산')
        with db.connection() as conn:
            snapshot = conn.execute('SELECT state,revision FROM projects WHERE id=?', (job['project_id'],)).fetchone()
        if snapshot['revision'] != payload['revision']:
            raise ValueError('분석 중 편집이 변경되어 기존 편집을 유지했어요. 최신 상태에서 다시 실행해 주세요.')
        before = json.loads(snapshot['state'])
        scenes = scene_search.Search(assets, before.get('scene_products', []), lambda: check_cancel(ident), '')
        frames_by_asset = {}
        for n, row in enumerate(scenes.records):
            # 장면 그림 특징(CLIP)도 같이 넘긴다: 비슷한 장면을 두 번 고르지 않게(원본 기록은 건드리지 않게 복사)
            vec = scenes.vectors[n] if n < len(scenes.vectors) else None
            frames_by_asset.setdefault(row['asset_id'], []).append({**row, 'vec': vec} if vec is not None else row)
        for asset_id, rows in frames_by_asset.items():
            try:
                scene_index.add_motion(asset_id, sorted(rows, key=lambda r: r['start']))   # 디테일 컷은 흔들리지 않은 장면을 고른다
            except Exception:
                pass
        style = payload['style']
        detected = None
        if style == 'auto':
            style, confidence, reasons = guided.detect_style(list(assets.values()), frames_by_asset)
            detected = {'style': style, 'confidence': confidence, 'reasons': reasons}
            # 자동 추정일 때 지침을 고치지 않았다면 추정한 유형의 기본 지침을 쓴다.
            if guided.is_default_text(payload['guideline']):
                payload['guideline'] = guided.default_for(style)
                detected['guideline'] = True
        # 영상 콘티의 '목표 N초'는 해석할 때만 앞에 붙인다(저장하는 지침 원문은 그대로).
        rules = guided.parse_guideline(guided.storyboard_guideline(payload['guideline'], payload.get('storyboard', '')), style)
        story_text = payload.get('storyboard', '') or ''
        if story_text.strip():
            # 영상 콘티 대사: 편의점·제품 이름으로 인식 오류를 고친 단어로 편집한다(저장된 인식 결과는 그대로).
            for asset in videos:
                if asset['analysis'].get('words'):
                    asset['analysis'] = {**asset['analysis'], 'words': conti.correct_words(asset['analysis']['words'], story_text)}
            said, seconds = conti.narration_lines(story_text, [w for a in videos for w in a['analysis'].get('words', [])])
            if said:
                # 콘티 앞 줄이 원본 어디에도 없으면 캡컷에서 따로 녹음하는 나레이션이다: 그 길이만큼 첫 부분을 베스트 컷으로 채운다.
                rules['post_narration'] = True
                rules['narration_seconds'] = seconds
                rules['applied'].append(f'영상 콘티 첫 {len(said)}줄은 원본에 없는 나레이션 → 첫 약 {seconds:.0f}초 나레이션 자리')
            # 콘티에 적은 대사 중 원본에서 실제로 말한 줄(후킹·마지막 질문 등)은 길이 때문에 빼지 않는다.
            rules['conti_lines'] = [line['text'] for line in conti.lines(story_text)
                                    if line['text'] not in said and len(guided.norm(line['text'])) >= 5]
            rules['conti_hints'] = conti.hints(story_text)
            if rules['conti_hints']:
                rules['applied'].append('영상 콘티 [실제 반응] 단서(' + ' · '.join(w for ws in rules['conti_hints'].values() for w in ws[:2]) + ')가 든 평가 우선')
        if rules.get('scenes') and scenes.records:
            # 지시문의 '남길 장면'마다 화면 검색(CLIP·OCR)으로 후보를 찾아 둔다.
            rules['scene_hits'] = {}
            for i, sc in enumerate(rules['scenes']):
                check_cancel(ident)
                try:
                    found = scenes.query(sc['text'])
                except Exception:
                    continue
                rules['scene_hits'][i] = [{'asset_id': h['asset_id'], 'start': h['start'], 'end': h['end'], 'exact': True} for h in found['exact']] + \
                                         [{'asset_id': h['asset_id'], 'start': h['start'], 'end': h['end'], 'exact': False} for h in found['supporting']]
        if payload.get('frame') in ('blur', 'fill', 'fit'):
            rules['frame'] = payload['frame']
        rules = guided.apply_profile(rules, before.get('style_profile'))
        with db.connection() as conn:
            title = conn.execute('SELECT name FROM projects WHERE id=?', (job['project_id'],)).fetchone()
        if title and guided.POST_NARRATION.search(title['name'] or '') and not rules.get('post_narration'):
            rules['post_narration'] = True   # 프로젝트 이름에 '후 나레이션'이 적힌 영상: 첫 부분을 나레이션 자리로 비워 둔다
            rules['applied'].append('프로젝트 이름의 "후 나레이션" → 첫 부분에 나레이션 자리')
        stage_log(ident, '제품 근거 계산 끝')
        speed = 1.   # 배속은 넣지 않는다(사용자가 캡컷에서 직접 적용)
        update(ident, .5, '지침에 따라 구간 선택·구성')
        for asset in videos:
            if asset['analysis'].get('words'):
                asset['_envelope'] = audio_envelope(asset)   # 말끝이 잘리지 않게 실제 음량으로 끝 여유를 정한다
        planned = guided.plan(videos, rules, frames_by_asset, scenes.evidence, before.get('fps', 30), lambda: check_cancel(ident))
        try:
            found = find_restarts(ident, videos, planned['clips'])
        except Cancelled:
            raise
        except Exception as exc:   # 다시 말한 곳 찾기가 실패해도 편집은 만든다
            stage_log(ident, f'다시 말한 곳 찾기 실패: {exc}')
            found = 0
        if found:
            update(ident, .55, f'버벅이며 다시 말한 앞 시도 {found}곳을 빼고 다시 구성')
            planned = guided.plan(videos, rules, frames_by_asset, scenes.evidence, before.get('fps', 30), lambda: check_cancel(ident))
            planned['warnings'].append(f'버벅이며 다시 말한 앞 시도 {found}곳은 빼고 마지막(끝까지 말한) 시도만 남겼어요.')
        for asset in videos:
            asset.pop('_envelope', None)   # 저장되는 데이터에 섞이지 않게
        lines = []
        for item in narration:
            lines += guided.narration_lines(item)
        previous = None
        for n, line in enumerate(lines):
            check_cancel(ident)
            update(ident, .5 + .1 * n / max(1, len(lines)), f'나레이션 {n + 1}/{len(lines)} · 어울리는 영상 후보 찾기')
            found = scenes.query(line['text'], previous, lambda: check_cancel(ident))
            previous = found['intent']
            keep = ['id', 'asset_id', 'filename', 'start', 'end', 'match_type', 'thumbnail', 'selection_reason', 'uncertainties']
            line['suggestions'] = [{k: c[k] for k in keep} for c in found['exact'][:3] + found['supporting'][:3]]
        report = {k: planned[k] for k in ['units', 'removed', 'moved', 'warnings', 'missing', 'review', 'seconds', 'target', 'style', 'applied', 'unapplied']}
        report.update(style_name=guided.STYLES[style]['name'], style_note=guided.STYLES[style]['note'], detected=detected,
                      narration=lines, narration_expected=guided.STYLES[style]['narration'])
        if not planned['clips']:
            return {'applied': False, **report, 'files': [], 'preview': True, 'notice': '선택할 구간을 찾지 못해 기존 편집을 유지했어요.'}
        check_cancel(ident)
        state = {**before, 'clips': planned['clips'], 'cut_removals': [], 'guided': report, 'speed': speed,
                 'guided_brief': {'guideline': payload['guideline'], 'style': style}}
        state.pop('script_edit', None)
        state.pop('script_brief', None)
        assets_full = {a['id']: a for a in assets.values()}
        timeline.validate_state(state, assets_full)
        if before.get('captions', {}).get('items'):
            state['captions'] = timeline.sync_captions(before, state, assets_full)
        with db.connection() as conn:
            conn.execute('BEGIN IMMEDIATE')
            row = conn.execute('SELECT state,revision FROM projects WHERE id=?', (job['project_id'],)).fetchone()
            if row['revision'] != payload['revision']:
                raise ValueError('분석 중 편집이 변경되어 기존 편집을 유지했어요. 최신 상태에서 다시 실행해 주세요.')
            if STOP.is_set() or conn.execute('SELECT cancel FROM jobs WHERE id=?', (ident,)).fetchone()['cancel']:
                raise Cancelled()
            if len(json.dumps(state, ensure_ascii=False).encode()) > 4 * 1024 * 1024:
                raise ValueError('편집 정보가 너무 큽니다. 원본을 나눠 주세요.')
            revision = row['revision'] + 1
            result = {'applied': True, **report, 'files': [], 'preview': True, 'revision': revision,
                      'signature': timeline.signature(state), 'render_signature': timeline.render_signature(state),
                      'before_seconds': timeline.duration(before['clips']), 'after_seconds': timeline.duration(state['clips'])}
            payload = {**payload, 'before_state': before, 'render_state': state}
            conn.execute('UPDATE projects SET state=?,revision=?,updated=? WHERE id=?',
                         (json.dumps(state, ensure_ascii=False), revision, time.time(), job['project_id']))
            conn.execute('UPDATE jobs SET payload=?,result=? WHERE id=?',
                         (json.dumps(payload, ensure_ascii=False), json.dumps(result, ensure_ascii=False), ident))
    try:
        exported = render(ident, {'state': {**payload['render_state'], 'captions': {'items': []}}, 'revision': result['revision'],
                                  'mode': 'full', 'preview': True, 'filename': '지침_자동편집_미리보기',
                                  'progress_offset': .6, 'progress_scale': .4})
    except Cancelled:
        raise
    except Exception as exc:
        return {**result, 'notice': '자동 편집은 적용됐어요. 미리보기 파일 생성 실패: ' + str(exc)[:500]}
    return {**result, **exported}


def _claim_next():
    with db.connection() as conn:
        conn.execute('BEGIN IMMEDIATE')
        # 방금 요청한 작업이 오래된 대기 작업 뒤에 갇히지 않도록 최신 요청부터 처리한다.
        row = conn.execute("SELECT * FROM jobs WHERE status='queued' ORDER BY created DESC LIMIT 1").fetchone()
        if not row:
            return None
        conn.execute("UPDATE jobs SET status='running',updated=? WHERE id=?", (time.time(), row['id']))
        waiting = conn.execute("SELECT id FROM jobs WHERE status='queued' ORDER BY created DESC").fetchall()
        for place, other in enumerate(waiting, 1):
            conn.execute("UPDATE jobs SET message=? WHERE id=?", (f'대기 중 (앞에 {place}개 작업이 먼저 처리됩니다)', other['id']))
    return row


def loop():
    # One worker / one uvicorn process. Durable queued jobs survive a server restart.
    with db.connection() as conn:
        # 원본 검사는 짧아서 이어서 하고, 오래 걸리는 분석·편집·렌더는 되살리지 않는다(예전 작업이 새 작업을 막던 문제).
        conn.execute("UPDATE jobs SET status='cancelled',message='이전 실행의 작업이라 중단했어요. 필요하면 다시 실행하세요.' WHERE kind!='ingest' AND status IN ('queued','running')")
        conn.execute("UPDATE jobs SET status='queued',message='서버 재시작 후 작업 재개' WHERE status='running'")
    while not STOP.wait(.3):
        try:
            row = _claim_next()
        except sqlite3.Error:
            continue   # DB가 잠깐 잠겼거나 준비 전이어도 작업 처리기가 죽지 않게 한다
        if not row:
            continue
        ident = row['id']
        try:
            check_cancel(ident)
            payload = json.loads(row['payload'])
            result = {'ingest': ingest, 'analyze': analyze, 'render': render, 'auto_cut': auto_cut, 'script_edit': edit_script,
                      'guided_edit': guided_edit}[row['kind']](ident, payload)
            check_cancel(ident)
            db.update_job(ident, status='completed', progress=1, message='완료', result=result)
            shutil.rmtree(DATA / 'work' / ident, ignore_errors=True)
        except Cancelled:
            if STOP.is_set():
                db.update_job(ident, status='queued', message='서버가 다시 시작하면 재개합니다.')
            else:
                db.update_job(ident, status='cancelled', message='작업을 취소했습니다.')
                shutil.rmtree(DATA / 'work' / ident, ignore_errors=True)
            shutil.rmtree(DATA / 'exports' / ident, ignore_errors=True)
        except Exception as exc:
            db.update_job(ident, status='failed', message=str(exc)[:3000])
            shutil.rmtree(DATA / 'exports' / ident, ignore_errors=True)
            if row['kind'] == 'ingest':
                with db.connection() as conn:
                    conn.execute("UPDATE assets SET status='invalid' WHERE id=?", (json.loads(row['payload'])['asset_id'],))


def start():
    STOP.clear()
    thread = threading.Thread(target=loop, daemon=True, name='studio-worker')
    thread.start()
    return thread
