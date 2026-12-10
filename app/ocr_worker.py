"""Inference-only child; killed by the parent on timeout, with no DB/tool imports."""
import json
from pathlib import Path
import sys


def recognize(image_path):
    from PIL import Image
    import numpy as np
    from rapidocr import RapidOCR, OCRVersion
    from app.ocr import model_paths
    models=model_paths()
    engine=RapidOCR(params={
        'Det.model_path':str(models['det']),'Cls.model_path':str(models['cls']),'Rec.model_path':str(models['rec']),
        'Det.ocr_version':OCRVersion.PPOCRV6,'Rec.ocr_version':OCRVersion.PPOCRV6,
        'EngineConfig.onnxruntime.intra_op_num_threads':2,
        'EngineConfig.onnxruntime.inter_op_num_threads':1,
    })
    with Image.open(image_path) as source:
        image=Image.new('RGBA',source.size,'white')
        image.alpha_composite(source.convert('RGBA'))
        result=engine(np.array(image.convert('RGB')))
    rows=[]
    if result.txts is not None:
        for text,score,box in zip(result.txts,result.scores,result.boxes):
            if not text.strip() or float(score)<.5:continue
            x1,y1=np.min(box,axis=0);x2,y2=np.max(box,axis=0)
            rows.append(dict(text=text,confidence=float(score),bbox=[float(x1),float(y1),float(x2),float(y2)]))
    # Group nearby boxes into layout rows, retaining left-to-right column association.
    rows.sort(key=lambda row:((row['bbox'][1]+row['bbox'][3])/2,row['bbox'][0]))
    groups=[]
    for row in rows:
        center=(row['bbox'][1]+row['bbox'][3])/2
        if groups and abs(center-groups[-1]['center'])<=max(5,(row['bbox'][3]-row['bbox'][1])*.5):
            groups[-1]['parts'].append(row)
        else:groups.append(dict(center=center,parts=[row]))
    lines=[]
    for group in groups:
        parts=sorted(group['parts'],key=lambda p:p['bbox'][0])
        lines.append(dict(text='  '.join(p['text'] for p in parts),confidence=min(p['confidence'] for p in parts),
            bbox=[min(p['bbox'][0] for p in parts),min(p['bbox'][1] for p in parts),
                  max(p['bbox'][2] for p in parts),max(p['bbox'][3] for p in parts)]))
    return {'lines':lines}


def main():
    image_path,result_path=map(Path,sys.argv[1:3])
    result_path.write_text(json.dumps(recognize(image_path),ensure_ascii=False),encoding='utf-8')


if __name__=='__main__':
    main()
