import hashlib
import importlib.metadata
import json
import threading
import time

from bookdozer import pronunciation
from bookdozer import occurrence_phones
from bookdozer.reading_plan import digest

from bookdozer.settings import CONFIG, MODELS
from bookdozer.extract import EXTRACTOR_VERSION
from bookdozer.speech_engines import NATIVE_RUNTIME, native_descriptor

DEFAULT_VOICE = 'am_michael'
APPROVED_ORDINARY_VOICES = ('am_michael', 'am_echo', 'am_onyx', 'am_liam')

QWEN3_VOICES = [
    {'id': 'qwen3-baritone-warm', 'name': 'Warm Studio Baritone', 'description': '46yo grounded Audible-style baritone · Qwen3-TTS 1.7B', 'lang': 'en-us', 'engine': 'qwen3'},
    {'id': 'qwen3-baritone-deep', 'name': 'Deep Bass-Baritone', 'description': '52yo resonant bass-baritone · Dark Fantasy & Thriller', 'lang': 'en-us', 'engine': 'qwen3'},
    {'id': 'qwen3-baritone-crisp', 'name': 'Crisp Broadcast Baritone', 'description': '44yo crisp documentary baritone · Sci-Fi & Non-Fiction', 'lang': 'en-us', 'engine': 'qwen3'},
    {'id': 'qwen3-baritone-classic', 'name': 'Distinguished Classic Baritone', 'description': '58yo mellow literary baritone · Classics & History', 'lang': 'en-us', 'engine': 'qwen3'},
    {'id': 'qwen3-aiden-baritone', 'name': 'Aiden (Baritone)', 'description': 'Rich calm American baritone alternate · Qwen3-TTS 1.7B', 'lang': 'en-us', 'engine': 'qwen3'},
]
QWEN3_VOICE_IDS = frozenset(v['id'] for v in QWEN3_VOICES)
WEB_VOICES = QWEN3_VOICES
WEB_DEFAULT_VOICE = 'qwen3-baritone-warm'

VOICES = [
    *QWEN3_VOICES,
    {'id': 'af_heart', 'name': 'Heart', 'description': 'American · feminine · warm', 'lang': 'en-us'},
    {'id': 'af_bella', 'name': 'Bella', 'description': 'American · feminine · bright', 'lang': 'en-us'},
    {'id': 'af_sarah', 'name': 'Sarah', 'description': 'American · feminine · clear', 'lang': 'en-us'},
    {'id': 'af_nicole', 'name': 'Nicole', 'description': 'American · feminine · soft', 'lang': 'en-us'},
    {'id': 'am_eric', 'name': 'Eric', 'description': 'American · masculine · steady', 'lang': 'en-us'},
    {'id': 'am_michael', 'name': 'Michael', 'description': 'American · masculine · grounded', 'lang': 'en-us'},
    {'id': 'am_fenrir', 'name': 'Fenrir', 'description': 'American · masculine · dramatic', 'lang': 'en-us'},
    {'id': 'am_onyx', 'name': 'Onyx', 'description': 'American · masculine · deep', 'lang': 'en-us'},
    {'id': 'am_adam', 'name': 'Adam', 'description': 'American · masculine · commanding', 'lang': 'en-us'},
    {'id': 'am_liam', 'name': 'Liam', 'description': 'American · masculine · articulate', 'lang': 'en-us'},
    {'id': 'am_echo', 'name': 'Echo', 'description': 'American · masculine · crisp', 'lang': 'en-us'},
    {'id': 'am_puck', 'name': 'Puck', 'description': 'American · masculine · lively', 'lang': 'en-us'},
    {'id': 'bf_emma', 'name': 'Emma', 'description': 'British · feminine · classic', 'lang': 'en-gb'},
    {'id': 'bf_isabella', 'name': 'Isabella', 'description': 'British · feminine', 'lang': 'en-gb'},
    {'id': 'bm_george', 'name': 'George', 'description': 'British · masculine', 'lang': 'en-gb'},
    {'id': 'bm_daniel', 'name': 'Daniel', 'description': 'British · masculine', 'lang': 'en-gb'},
    {'id': 'bm_lewis', 'name': 'Lewis', 'description': 'British · masculine', 'lang': 'en-gb'},
]
ORDINARY_VOICES = [next(v for v in VOICES if v['id'] == vid) for vid in APPROVED_ORDINARY_VOICES]
STYLES = [
    {'id': 'natural', 'name': 'Natural', 'description': 'An even pace with standard pauses.', 'speed': 1.0, 'pause': 0.22},
    {'id': 'unhurried', 'name': 'Unhurried', 'description': 'A little slower, with room between passages.', 'speed': 0.90, 'pause': 0.42},
    {'id': 'brisk', 'name': 'Brisk', 'description': 'A quicker pace and shorter pauses.', 'speed': 1.10, 'pause': 0.14},
]
PREVIEW_TEXT = 'At the end of the garden, a small wooden gate opened onto the hills. The morning was quiet. She put the book in her pocket, took one last look at the house, and set off. Somewhere beyond the trees, a new story was waiting to be told.'
MODEL = None
LOCK = threading.Lock()
ENGINE_VERSION = 'kokoro-onnx-' + importlib.metadata.version('kokoro-onnx')


def cpu_descriptor():
    return {'runtime':ENGINE_VERSION,'model':CONFIG['model_sha256'],'voices':CONFIG['voices_sha256']}


def is_qwen3(options):
    if not options:
        return False
    if str(options.get('voice') or '') in QWEN3_VOICE_IDS:
        return True
    if options.get('tts_engine') == 'qwen3':
        return True
    rt = str((options.get('_engine') or {}).get('runtime') or '')
    return rt.startswith('qwen3-tts-')


def engine_descriptor(options=None):
    if is_qwen3(options):
        selected = (options or {}).get('_engine')
        if selected and str(selected.get('runtime', '')).startswith('qwen3-tts-'):
            return dict(selected)
        from bookdozer import qwen3_local
        return qwen3_local.descriptor((options or {}).get('voice'))
    selected=(options or {}).get('_engine') or cpu_descriptor()
    native=native_descriptor(CONFIG['model_sha256'],CONFIG['voices_sha256'])
    if selected not in (cpu_descriptor(),native):
        raise ValueError('This job requires its original speech engine/model. Start a new edition to change it.')
    return dict(selected)


def is_native(options):
    return (options.get('_engine') or {}).get('runtime')==NATIVE_RUNTIME


def default_engine(voice=None):
    if voice and str(voice) in QWEN3_VOICE_IDS:
        from bookdozer import qwen3_local
        return qwen3_local.descriptor(voice)
    if CONFIG.get('speech_backend')=='native_cuda':
        from bookdozer import native_speech
        if native_speech.available():return native_descriptor(CONFIG['model_sha256'],CONFIG['voices_sha256'])
    return cpu_descriptor()


def engine_label():
    from bookdozer import qwen3_local
    if qwen3_local.available():
        return 'Qwen3-TTS 1.7B · local GPU'
    return 'Kokoro · local GPU preferred' if CONFIG.get('speech_backend')=='native_cuda' else 'Kokoro · local CPU'


def capabilities(options=None):
    if is_qwen3(options):
        return {'id': 'qwen3', 'runtime': engine_descriptor(options)['runtime'], 'sample_rate': 24000,
                'direction': True, 'cloning': True, 'pace': False, 'pronunciation': 'respelling'}
    return {'id': 'kokoro', 'runtime': engine_descriptor(options)['runtime'], 'sample_rate': 24000,
            'direction': False, 'cloning': False, 'pace': True, 'pronunciation': 'respelling'}


def profile_snapshot(options):
    # A JSON snapshot is saved with the plan; callers cannot mutate it by editing options.
    engine=engine_descriptor(options)
    if is_qwen3(options):
        result = {'schema': 1, 'engine': capabilities(options), 'model': engine['model'],
                  'voice': dict(voice_info(options['voice'])), 'style': dict(style_info(options['style'])),
                  'pace': options['pace'], 'effective_speed': effective_speed(options),
                  'pause_policy': 'paragraph' if options.get('pause_mode')=='paragraph' else 'legacy_chunk',
                  'skip_notes': options['skip_notes'], 'skip_frontmatter': options['skip_frontmatter'],
                  'renderer': engine}
        for key in ('paragraph_pause','chapter_pause','pronunciations','profile','_dictionaries'):
            if key in options:result[key]=options[key]
        return result
    result = {'schema': 1, 'engine': capabilities(options), 'model_sha256': engine['model'],
            'voices_sha256': CONFIG['voices_sha256'], 'voice': dict(voice_info(options['voice'])),
            'style': dict(style_info(options['style'])), 'pace': options['pace'],
            'effective_speed': effective_speed(options), 'pause_policy': 'paragraph' if options.get('pause_mode')=='paragraph' else 'legacy_chunk',
            'skip_notes': options['skip_notes'], 'skip_frontmatter': options['skip_frontmatter']}
    for key in ('paragraph_pause','chapter_pause','pronunciations','profile','_dictionaries'):
        if key in options:result[key]=options[key]
    if options.get('_occurrences'):
        result['context_pronunciations']={'renderer':options['_context_renderer'],
            'occurrences':options['_occurrences'],'approvals':options.get('_annotation_provenance',[])}
    if is_native(options):result['renderer']=engine
    if options.get('_pause_policy'):result['contextual_pauses']=options['_pause_policy']
    return result


def voice_info(voice):
    return next(v for v in VOICES if v['id'] == voice)


def style_info(style):
    return next(s for s in STYLES if s['id'] == style)


def effective_speed(options):
    return max(0.5, min(2.0, options['pace'] * style_info(options['style'])['speed']))


def cache_key(bid, options, source_stamp='', extraction_version=EXTRACTOR_VERSION):
    audio_options={k:v for k,v in options.items() if k not in {'_engine','_dictionaries','_profile_pronunciations','profile','_annotation_provenance'}}
    engine=engine_descriptor(options)
    if is_qwen3(options):
        value = {'book': bid, 'options': audio_options, 'engine': engine['runtime'], 'model': engine['model'], 'renderer': engine, 'source': source_stamp, 'extractor': extraction_version}
        return hashlib.sha256(json.dumps(value, sort_keys=True).encode()).hexdigest()
    value = {'book': bid, 'options': audio_options, 'engine': ENGINE_VERSION, 'model': CONFIG['model_sha256'], 'voices': CONFIG['voices_sha256'], 'source': source_stamp, 'extractor': extraction_version}
    if is_native(options):value.update(engine=engine['runtime'],model=engine['model'],renderer=engine)
    return hashlib.sha256(json.dumps(value, sort_keys=True).encode()).hexdigest()


def load():
    global MODEL
    if MODEL is None:
        import onnxruntime as ort
        from kokoro_onnx import Kokoro
        for name,expected in [('kokoro-v1.0.onnx',CONFIG['model_sha256']),('voices-v1.0.bin',CONFIG['voices_sha256'])]:
            with (MODELS/name).open('rb') as stream:
                if hashlib.file_digest(stream,'sha256').hexdigest()!=expected:
                    raise ValueError('The original speech model or voice file changed; restore its pinned artifact.')
        options = ort.SessionOptions()
        options.intra_op_num_threads = CONFIG.get('cpu_threads', 6)
        options.inter_op_num_threads = 1
        session = ort.InferenceSession(str(MODELS / 'kokoro-v1.0.onnx'), sess_options=options, providers=['CPUExecutionProvider'])
        MODEL = Kokoro.from_session(session, str(MODELS / 'voices-v1.0.bin'))
    return MODEL


def generate(text, options, path):
    if is_qwen3(options):
        from bookdozer import qwen3_local
        remapped, _, _ = pronunciation.remap(text, options.get('pronunciations', []), [])
        pause = options.get('_pause_seconds', style_info(options.get('style', 'natural'))['pause'])
        return qwen3_local.render(remapped, options, path, pause_seconds=pause)
    import numpy as np
    import soundfile as sf
    start = time.perf_counter()
    engine=engine_descriptor(options)
    source_text=text
    occurrences=options.get('_chunk_occurrences',[])
    if occurrences and options.get('_context_renderer')!=1:
        raise ValueError('This narration requires its original context-pronunciation renderer.')
    text,mapped,skipped=pronunciation.remap(text,options.get('pronunciations',[]),occurrences)
    phone_input=None;outcomes=[]
    with LOCK:
        k = load()
        lang=voice_info(options['voice'])['lang']
        if mapped:phone_input,outcomes=occurrence_phones.align(text,mapped,k.tokenizer,lang=lang)
        arguments={'voice':options['voice'],'speed':effective_speed(options),'lang':lang}
        if phone_input is not None:arguments['is_phonemes']=True
        capture=bool(options.get('_pause_policy'))
        spoken=[]
        if is_native(options):
            from bookdozer import native_speech
            if capture:
                audio,rate,spoken=native_speech.render(k,phone_input if phone_input is not None else text,arguments,engine,return_timings=True)
            else:audio,rate=native_speech.render(k,phone_input if phone_input is not None else text,arguments,engine)
        else:
            if capture:audio,rate,spoken=k.create_timed(phone_input if phone_input is not None else text,**arguments)
            else:audio, rate = k.create(phone_input if phone_input is not None else text,**arguments)
    if len(audio) < rate * 0.1 or not np.isfinite(audio).all() or np.max(np.abs(audio)) < 0.0001:
        raise ValueError('The speech engine produced invalid or silent audio.')
    pause=options.get('_pause_seconds',style_info(options['style'])['pause'])
    audio = np.concatenate([audio, np.zeros(int(rate * pause), dtype=np.float32)])
    temp = path.with_suffix('.tmp.wav')
    sf.write(str(temp), audio, rate, subtype='PCM_16')
    temp.replace(path)
    if capture:
        from bookdozer.context_pauses import file_hash
        target=path.with_suffix('.timings.json');temporary=target.with_suffix('.tmp.json')
        timing_receipt={'schema':1,'input_sha256':digest({'text':source_text,'policy':options['_pause_policy']}),
            'wave_sha256':file_hash(path),'timings':[{'phoneme':t.phoneme,'start':t.start,'end':t.end} for t in spoken]}
        timing_receipt['sha256']=digest(timing_receipt)
        temporary.write_text(json.dumps(timing_receipt),encoding='utf-8')
        temporary.replace(target)
    if is_native(options):
        with path.open('rb') as stream:wave_sha=hashlib.file_digest(stream,'sha256').hexdigest()
        target=path.with_suffix('.engine.json');temporary=target.with_suffix('.tmp.json')
        temporary.write_text(json.dumps({'schema':1,'engine':engine,'input_sha256':context_identity(source_text,options),
                                         'wave_sha256':wave_sha}),encoding='utf-8');temporary.replace(target)
    if occurrences:
        with path.open('rb') as stream:wave_sha=hashlib.file_digest(stream,'sha256').hexdigest()
        receipt={'schema':1,'input_sha256':context_identity(source_text,options),'wave_sha256':wave_sha,
                 'outcomes':skipped+outcomes,'phone_input_sha256':hashlib.sha256(phone_input.encode()).hexdigest() if phone_input else None}
        target=path.with_suffix('.pronunciation.json');temporary=target.with_suffix('.tmp.json')
        temporary.write_text(json.dumps(receipt),encoding='utf-8');temporary.replace(target)
    return len(audio) / rate, time.perf_counter() - start


def context_identity(text, options):
    value={'schema':1,'text':text,'occurrences':options.get('_chunk_occurrences',[]),
                   'dictionary':options.get('pronunciations',[]),'voice':options['voice'],
                   'style':options['style'],'pace':options['pace'],'pause':options.get('_pause_seconds'),
                   'engine':ENGINE_VERSION,'model':CONFIG['model_sha256'],'renderer':options.get('_context_renderer')}
    if is_native(options):value['speech_renderer']=engine_descriptor(options)
    if options.get('_pause_policy'):value['pause_policy']=options['_pause_policy']
    return digest(value)


def validate_cached(text,options,path):
    if options.get('_pause_policy'):
        from bookdozer.context_pauses import file_hash
        row=json.loads(path.with_suffix('.timings.json').read_text(encoding='utf-8'))
        if (row.get('sha256')!=digest({k:v for k,v in row.items() if k!='sha256'})
            or row.get('input_sha256')!=digest({'text':text,'policy':options['_pause_policy']}) or row.get('wave_sha256')!=file_hash(path)):
            raise ValueError('The cached pause timing input/audio changed.')
    if is_native(options):
        row=json.loads(path.with_suffix('.engine.json').read_text(encoding='utf-8'))
        with path.open('rb') as stream:wave_sha=hashlib.file_digest(stream,'sha256').hexdigest()
        if row.get('schema')!=1 or row.get('engine')!=engine_descriptor(options) or row.get('input_sha256')!=context_identity(text,options) or row.get('wave_sha256')!=wave_sha:
            raise ValueError('The cached GPU audio or renderer identity changed.')
    return context_receipt(text,options,path)


def context_receipt(text,options,path):
    if not options.get('_chunk_occurrences'):return None
    row=json.loads(path.with_suffix('.pronunciation.json').read_text(encoding='utf-8'))
    with path.open('rb') as stream:wave_sha=hashlib.file_digest(stream,'sha256').hexdigest()
    if row.get('schema')!=1 or row.get('input_sha256')!=context_identity(text,options) or row.get('wave_sha256')!=wave_sha:
        raise ValueError('The reviewed pronunciation audio or input changed.')
    expected={o['id'] for o in options['_chunk_occurrences']}
    if {o['id'] for o in row['outcomes']}!=expected:
        raise ValueError('The pronunciation receipt omits a reviewed occurrence.')
    return row


def web_voices():
    """Voices offered in the web UI: Qwen3 baritones when the local Qwen3 GPU engine is installed,
    otherwise every English Kokoro voice (CPU-friendly). Override with config `web_voices`: "qwen3"/"kokoro"/"all"."""
    from bookdozer import qwen3_local
    choice = CONFIG.get('web_voices', 'auto')
    kokoro = [v for v in VOICES if v['id'] not in QWEN3_VOICE_IDS]
    if choice == 'all':
        return [*QWEN3_VOICES, *kokoro]
    if choice == 'qwen3' or (choice == 'auto' and qwen3_local.available()):
        return QWEN3_VOICES
    return kokoro


def web_default_voice():
    ids = [v['id'] for v in web_voices()]
    configured = CONFIG.get('default_voice')
    if configured in ids:
        return configured
    return WEB_DEFAULT_VOICE if WEB_DEFAULT_VOICE in ids else (DEFAULT_VOICE if DEFAULT_VOICE in ids else ids[0])
