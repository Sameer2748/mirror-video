#!/usr/bin/env python3
"""MiniMax on a pre-audited, frame-aligned mask video and a constant-FPS source.

Same model call as motion_worker.py. A chunk never spans a shot cut: --masks-json gives the
shot start of every frame (subtitle_mask.py), so the model never mixes two shots in one window.
Progress is printed as `frames N / total` for the pod job.
"""
import argparse, json, math, os, subprocess, time
from fractions import Fraction
from pathlib import Path
import cv2 as cv
import numpy as np
import torch
from diffusers.models import AutoencoderKLWan
from diffusers.schedulers import UniPCMultistepScheduler
from pipeline_minimax_remover import Minimax_Remover_Pipeline
from transformer_minimax_remover import Transformer3DModel

MAX_PIXELS=960*512

def main():
 ap=argparse.ArgumentParser()
 ap.add_argument('--source',required=True)
 ap.add_argument('--mask',required=True,help='Lossless binary mask video aligned to source, white means repair')
 ap.add_argument('--output',required=True)
 ap.add_argument('--weights',default='weights')
 ap.add_argument('--crop',nargs=4,type=int,metavar=('X','Y','W','H'),required=True)
 ap.add_argument('--chunk-frames',type=int,default=49)
 ap.add_argument('--lossless',action='store_true')
 ap.add_argument('--final-mask-output',help='Save actual composited support as a lossless binary FFV1 .mkv')
 ap.add_argument('--masks-json',help='subtitle_mask.py records: chunks break at each shot start')
 args=ap.parse_args()
 cv.setNumThreads(2);torch.set_num_threads(2)
 if args.chunk_frames<1 or args.chunk_frames>81:ap.error('chunk-frames must be 1..81')
 source=cv.VideoCapture(args.source);mask=cv.VideoCapture(args.mask)
 info=json.loads(subprocess.check_output(['ffprobe','-v','error','-select_streams','v:0','-show_entries','stream=r_frame_rate,avg_frame_rate','-of','json',args.source],text=True))['streams'][0]
 if info['r_frame_rate']!=info['avg_frame_rate']:raise ValueError('Variable or unusual frame rate requires explicit handling')
 rate=info['avg_frame_rate']; fps=float(Fraction(rate))
 n=int(source.get(cv.CAP_PROP_FRAME_COUNT))
 width=int(source.get(cv.CAP_PROP_FRAME_WIDTH));height=int(source.get(cv.CAP_PROP_FRAME_HEIGHT))
 if n<1 or fps<=0 or n!=int(mask.get(cv.CAP_PROP_FRAME_COUNT)) or abs(fps-mask.get(cv.CAP_PROP_FPS))>1e-4 or (width,height)!=(int(mask.get(3)),int(mask.get(4))):
  raise ValueError('Source and mask must have matching dimensions, constant FPS and frame count')
 starts=set()
 if args.masks_json:
  recs=json.loads(Path(args.masks_json).read_text())['records']
  if len(recs)!=n:raise ValueError(f'masks.json has {len(recs)} frames, source has {n}')
  starts={int(r.get('shot') or 0) for r in recs}
 x,y,w,h=args.crop
 if x<0 or y<0 or w<1 or h<1 or x+w>width or y+h>height:raise ValueError('Crop is outside frame')
 # The L40S holds 49 frames of about 960x512 (ROTB, HIH). A 2160-wide crop (KOTU) asked for 51 GB:
 # bigger crops go to the model scaled down, and only the masked pixels come back, scaled up.
 s=min(1.0,math.sqrt(MAX_PIXELS/(w*h)));sw,sh=max(32,round(w*s)),max(32,round(h*s))
 W=math.ceil(sw/32)*32;H=math.ceil(sh/32)*32
 if s<1:print(f'crop {w}x{h} runs at {sw}x{sh} in the model',flush=True)
 weights=Path(args.weights)
 pipe=Minimax_Remover_Pipeline(transformer=Transformer3DModel.from_pretrained(weights/'transformer',torch_dtype=torch.float16),
  vae=AutoencoderKLWan.from_pretrained(weights/'vae',torch_dtype=torch.float16),
  scheduler=UniPCMultistepScheduler.from_pretrained(weights/'scheduler')).to('cuda:0')
 out=Path(args.output);tmp=out.with_name(out.stem+'.partial'+out.suffix)
 codec=['-c:v','ffv1','-level','3'] if args.lossless else ['-c:v','libx264','-preset','fast','-crf','15','-pix_fmt','yuv420p']
 cmd=['ffmpeg','-nostdin','-v','error','-y','-f','rawvideo','-pix_fmt','bgr24','-s',f'{width}x{height}','-r',rate,'-i','pipe:0','-i',args.source,'-map','0:v:0','-map','1:a?',*codec,'-c:a','copy',str(tmp)]
 done=0;enc=subprocess.Popen(cmd,stdin=subprocess.PIPE)
 maskenc=None;masktmp=None
 if args.final_mask_output:
  maskout=Path(args.final_mask_output)
  if maskout.suffix.lower()!='.mkv':raise ValueError('Final mask output must be a .mkv file')
  masktmp=maskout.with_name(maskout.stem+'.partial.mkv')
  maskcmd=['ffmpeg','-nostdin','-v','error','-y','-f','rawvideo','-pix_fmt','gray','-s',f'{width}x{height}','-r',rate,'-i','pipe:0','-an','-c:v','ffv1','-level','3',str(masktmp)]
  maskenc=subprocess.Popen(maskcmd,stdin=subprocess.PIPE)
 try:
  while done<n:
   frames=[];masks=[]
   for k in range(min(args.chunk_frames,n-done)):
    if k and (done+k) in starts:break
    ok,f=source.read();good,m=mask.read()
    if not ok or not good:raise ValueError(f'Decode failed at frame {done+len(frames)}')
    binary=cv.cvtColor(m,cv.COLOR_BGR2GRAY)>127
    outside=binary.copy();outside[y:y+h,x:x+w]=False
    if outside.any():raise ValueError(f'Mask outside crop at frame {done+len(frames)}')
    frames.append(f);masks.append(binary.astype('uint8'))
   final_support=[np.zeros((height,width),dtype=np.uint8) for _ in frames] if maskenc else None
   if any(m.any() for m in masks):
    crops=[cv.cvtColor(f[y:y+h,x:x+w],cv.COLOR_BGR2RGB) for f in frames]
    inner=[cv.erode(m[y:y+h,x:x+w],cv.getStructuringElement(cv.MORPH_CROSS,(3,3)),iterations=6) for m in masks]
    if s<1:
     crops=[cv.resize(c,(sw,sh),interpolation=cv.INTER_AREA) for c in crops]
     inner=[(cv.resize(m.astype('float32'),(sw,sh),interpolation=cv.INTER_AREA)>0).astype('uint8') for m in inner]
    crops=[cv.copyMakeBorder(c,0,H-sh,0,W-sw,cv.BORDER_REFLECT_101) for c in crops]
    inner=[cv.copyMakeBorder(m,0,H-sh,0,W-sw,cv.BORDER_CONSTANT,value=0) for m in inner]
    real=len(frames);length=max(5,1+4*math.ceil((real-1)/4))
    imgs=torch.from_numpy(np.stack(crops+[crops[-1]]*(length-real))).float().div_(127.5).sub_(1)
    ms=torch.from_numpy(np.stack(inner+[inner[-1]]*(length-real))).unsqueeze(-1).float()
    with torch.inference_mode():
     result=pipe(images=imgs,masks=ms,height=H,width=W,num_frames=length,num_inference_steps=6,iterations=6,generator=torch.Generator(device='cuda').manual_seed(42)).frames[0]
    if result.shape!=(length,H,W,3) or not np.isfinite(result).all():raise RuntimeError('Unexpected output')
    for i,f in enumerate(frames):
     target=masks[i][y:y+h,x:x+w]
     dist=cv.distanceTransform(target,cv.DIST_L2,cv.DIST_MASK_PRECISE)
     alpha=np.clip((dist-1)/6,0,1)[:,:,None]
     if final_support is not None:final_support[i][y:y+h,x:x+w]=(alpha[:,:,0]>0).astype('uint8')*255
     g=np.rint(np.clip(result[i,:sh,:sw,::-1],0,1)*255).astype('uint8')
     if s<1:g=cv.resize(g,(w,h),interpolation=cv.INTER_CUBIC)
     part=f[y:y+h,x:x+w];part[:]=np.rint(part*(1-alpha)+g*alpha).astype('uint8')
   for i,f in enumerate(frames):
    enc.stdin.write(f.tobytes())
    if maskenc:maskenc.stdin.write(final_support[i].tobytes())
   done+=len(frames);print('frames',done,'/',n,flush=True)
 finally:
  source.release();mask.release();enc.stdin.close()
  if maskenc:maskenc.stdin.close()
 code=enc.wait()
 maskcode=maskenc.wait() if maskenc else 0
 if code or maskcode:raise RuntimeError('Video or final mask encoder failed')
 if maskenc:os.replace(masktmp,maskout)
 os.replace(tmp,out)
 print('Finished',done,'frames. Verify timestamps, audio and visual QC.',flush=True)
if __name__=='__main__':main()
