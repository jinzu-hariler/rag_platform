from faster_whisper import WhisperModel
from pathlib import Path
import av
source = Path(r'C:\Users\fs0066\Documents\xwechat_files\wxid_1ubszg3uopwi22_26df\msg\file\2026-12\11月30日 2.m4a')
out = Path(r'D:\fosho_code\rag_agent\output\meeting-transcription\11月30日-2.txt')
with av.open(str(source)) as container:
    print('duration_seconds:', container.duration / av.time_base, flush=True)
print('Loading model', flush=True)
model = WhisperModel('small', device='cpu', compute_type='int8', cpu_threads=6)
segments, info = model.transcribe(str(source), language='zh', beam_size=5, vad_filter=True)
with out.open('w', encoding='utf-8') as f:
    for s in segments:
        line = f'[{int(s.start)//60:02d}:{int(s.start)%60:02d} - {int(s.end)//60:02d}:{int(s.end)%60:02d}] {s.text}'
        f.write(line+'\n'); f.flush()
        print(line, flush=True)
print('DONE', out, flush=True)
