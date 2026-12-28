const clamp=(x,a=0,b=1)=>Math.max(a,Math.min(b,x)),S=(a,b,x)=>{let u=clamp((x-a)/(b-a));return u*u*(3-2*u)}
const num=x=>Math.round(x*1000)/1000
const G=(s,k)=>'<g '+k+'>'+s+'</g>'
const path=(d,c,w=0,a=1)=>'<path d="'+d+'" opacity="'+num(a)+'" '+(w?'fill="none" stroke="'+c+'" stroke-width="'+w+'" stroke-linecap="round"':'fill="'+c+'"')+'/>'
const dot=(x,y,r,c,a=1)=>'<circle cx="'+x+'" cy="'+y+'" r="'+r+'" fill="'+c+'" opacity="'+num(clamp(a))+'"/>'
const halo=(x,y,w,h,c,a)=>'<ellipse cx="'+x+'" cy="'+y+'" rx="'+w+'" ry="'+h+'" fill="url(#'+c+')" opacity="'+num(clamp(a))+'"/>'
const star=(x,y,r,c,a=1)=>G(path('M0 -1 Q.04 -.1 .88 0 Q.04 .08 0 1 Q-.07 .1 -.88 0 Q-.045 -.1 0 -1',c), 'opacity="'+num(a)+'" transform="translate('+x+' '+y+') scale('+r+')"')
const url=x=>'url(#'+x+')'
function gradient(id,colors,radial=false,axis=''){
 const el=radial?'radialGradient':'linearGradient'
 return '<'+el+' id="'+id+'" '+axis+'>'+colors.map(([pct,c,a=1])=>'<stop offset="'+pct+'%" stop-color="'+c+'" stop-opacity="'+a+'"/>').join('')+'</'+el+'>'
}
function defs(){
 let out=gradient('rim',[[0,'#5c91fc',0],[16,'#69c9ff',.94],[35,'#d3faff'],[52,'#fffdeb'],[70,'#96edff'],[90,'#6eb9ff'],[100,'#a9d7ff',0]])
 out+=gradient('wing',[[0,'#5c96fc',0],[20,'#84c7ff'],[51,'#c6f4ff'],[82,'#9bddff'],[100,'#8bb1ff',.03]])
 out+=gradient('metal',[[0,'#4a9ee8',0],[28,'#7fc7ff'],[68,'#f8fcff'],[92,'#ffd291'],[100,'#e09e57',.1]])
 out+=gradient('glass',[[0,'#070f27',.05],[13,'#0a203b',.72],[32,'#093052',.96],[54,'#082343'],[85,'#112c54',.75],[100,'#060f27',.05]])
 out+=gradient('badge',[[0,'#154069'],[38,'#0c213e'],[100,'#060f21']],false,'x2=".4" y2="1"')
 out+=gradient('band',[[0,'#98eeff'],[33,'#396e9c'],[77,'#28476a'],[100,'#67b9df']],false,'x2=".8" y2="1"')
 for(const [name,c] of Object.entries({aqua:'#55c6ff',lit:'#dffcff',sky:'#269aff',ember:'#ffba54',ink:'#020818',lav:'#737bff'}))out+=gradient(name,[[0,c,1],[25,c,.54],[65,c,.1],[100,c,0]],true)
 return '<defs>'+out+plumeDefs()+'</defs>'
}
function emblem(state='idle'){
 let off=state==='off',busy=state==='reading'
 let a='<circle cx="0" cy="1" r="15.7" fill="#000817" opacity=".44"/><circle cx="0" cy="0" r="14.7" stroke="'+(off?'#7b8d9f':url('band'))+'" stroke-width="1" fill="'+(off?'#1b293a':url('badge'))+'"/>'
 if(!off){
  a+=watchMark()
  if(busy){
   a+=halo(.2,0,9,9,'ember',.27)
   // 金色弧线和头部亮点由原生图层单独绘制和旋转，右下角的读屏指示点保持静止。
   a+=dot(10.3,10.2,3.65,'#071321')+dot(10.3,10.2,2.42,'#ffbd61')
  }
 }else{
  a+=offMark()
 }
 return a
}
const quill="M 987.351 226.404 C 1001.683 295.145 997.335 363.234 975.438 428 C 957.058 482.363 926.79 532.444 881 568.18 C 830.051 607.943 779.119 626.172 709.087 646.446 C 786.274 644.109 836.031 626.292 899.054 592.378 C 863.363 642.981 835.905 691.059 795.263 733 C 737.961 792.132 653.217 803.605 568.774 803.264 C 621.551 818.152 654.105 821.633 705.471 810.671 C 657.929 848.564 603.135 865.766 548 868.579 C 487.669 871.657 444.495 873.117 403 923.154 C 384.253 945.76 369.225 969.873 355 995.647 C 347.406 1009.406 331.905 1024.728 315.061 1016 C 301.99 1009.227 303.349 987.339 308.123 976 C 331.183 921.234 362.294 869.594 385.802 815 C 390.34 804.462 387.602 794.926 385.436 784 C 375.729 735.031 380.843 689.605 400.467 644 C 426.335 583.883 464.516 536.032 517.67 494.374 C 502.578 540.87 500.02 576.053 510.534 627.377 C 517.236 538.363 542.266 475.967 605.577 421 C 659.999 373.75 722.196 348.071 789.578 325 C 833.542 309.947 878.097 297.42 919 274.646 C 943.848 260.811 964.932 245.61 987.351 226.404 Z M 840.503 424.182 C 735.645 473.957 651.209 539.33 576 617.742 C 491.974 705.347 410.541 804.092 370.43 927.049 C 441.355 824.389 502.63 733.756 582.591 645 C 660.368 558.668 737.451 493.251 840.503 424.182 Z"
function plumeDefs(){
 return gradient('opal',[[0,'#667dff'],[24,'#94d8ff'],[47,'#dcffff'],[76,'#70ddff'],[94,'#90b2ff'],[100,'#afadff']],false,'x1="0" y1=".9" x2=".96" y2=".05"')+
 gradient('iceleaf',[[0,'#afdbff'],[21,'#79baff'],[57,'#b3f2ff'],[86,'#f4ffff'],[100,'#fce6ab']],false,'x1=".25" x2=".71" y1="1" y2="0"')+
 gradient('pane',[[0,'#396e9e',.80],[20,'#174978',.7],[61,'#0b2b50',.85],[100,'#265585',.75]],false,'x1="0" y1="0" x2=".52" y2="1"')+
 gradient('gilt',[[0,'#fffbd6'],[52,'#ffdb88'],[100,'#fcaf55']],false,'x1="0" y1="0" x2=".75" y2="1"')
}
function brand(scale){
  const shape='<path d="'+quill+'" fill-rule="evenodd" fill="url(#iceleaf)" />'
  return G(shape,'transform="scale('+scale+') translate(-650 -620)"')
}
function watchMark(){
 let a=halo(0,0,14,13,'aqua',.27)
 let lines='M-9 -2.5 V-4.4 Q-9 -7 -6.4 -7 H-3.25 M3.8 -7 H6.4 Q9 -7 9 -4.4 V-2.7 M9 2.6 V4.4 Q9 7 6.4 7 H3.5 M-3.5 7 H-6.4 Q-9 7 -9 4.4 V2.7'
 a+=G(path(lines,'#8fceff',1.20,.99),'transform="scale(1.025 1.145)"')
 return a+brand(.01525)
}
function captionText(english,zh,en,x,color) {
 const style=english
  ? 'font-family="Helvetica Neue, sans-serif" font-weight="500" font-size="15.5" letter-spacing=".1"'
  : 'font-family="PingFang SC, Helvetica Neue, sans-serif" font-weight="550" font-size="16" letter-spacing=".8"'
 return '<text y="'+(english?5.4:5.65)+'" x="'+x+'" fill="'+color+'" '+style+' text-anchor="middle">'+(english?en:zh)+'</text>'
}
function caption(x,y,t,english,compact=false) {
 const intro=S(compact?.025:.12,compact?.21:.31,t),fade=1-S(1.08,1.35,t)
 const k=Math.min(intro,fade)
 const label=captionText(english,'已允许看屏幕','Screen access allowed',compact?10:0,'#f2faff')
 const box=english?(compact?111:101):(compact?74:68)
 const chip='<rect x="-'+box+'" y="-17.5" width="'+(box*2)+'" height="35" rx="17.5" stroke="#80ccff" stroke-opacity=".55" stroke-width=".85" fill="#06172e" fill-opacity=".92"/>'
 let s=chip+label
 if(compact)s+=G(path('M-57 -1 L-53 3.5 L-45 -5','#ffe3a0',2.05),'transform="translate('+(english?-37:0)+' 0)"')
 return G(s,'opacity="'+num(k)+'" transform="translate('+x+' '+num(y+4*(1-intro)-3*(1-fade))+')"')
}
function permission(t,lang='zh'){
 if(t>=1.36)return ''
 const settle=S(.0,.54,t),easeOut=1-Math.pow(1-clamp(t/.37),3)
 const fall=S(1.0,1.35,t),appear=S(0,.13,t)
 const pulse=Math.exp(-(((t-.51)/.115)**2))
 let a=''
 a+=halo(0,-7,157,110,'ink',.71)+halo(0,-9,152,118,'sky',.42)+halo(1,-4,85,61,'aqua',.33)
 const panel=(d)=>'<rect x="-60" y="-39" width="120" height="78" rx="14" '+d+'/>'
 let screen=panel('fill="url(#pane)" stroke="#7dceff" stroke-opacity=".56" stroke-width=".9"')
 screen+=halo(1,1,64,50,'aqua',.24+ .24*pulse)
 screen+=path('M-45 -37 H46 Q55 -37 57 -28 C21 2 -27 -15 -58 8 V-26 Q-58 -37 -45 -37','#cbeaff',0,.055)
 screen+=path('M-36 -36.8 H37',url('rim'),.55,.73)
 screen+=path('M-39 36.85 H39',url('rim'),.75,.64)
 const d='M-60 -15 V-26 C-60 -34 -55 -39 -47 -39 H-33'
 for(let x of [1,-1])for(let y of [1,-1]){
   const gap=(1-easeOut)*13
   let s=path(d,'#4abfff',8,.09)+path(d,'#66cfff',4,.2)+path(d,'#baf4ff',2.12,.96)+path(d,'#fdffff',.72,.96)
   s+=halo(-56,-35,26,22,'aqua',.36+pulse*.24)
   screen+=G(s,'transform="scale('+x+' '+y+') translate('+(-gap)+' '+(-gap*.85)+')"')
 }
 a+=G(screen,'opacity="'+num(appear)+'" transform="scale('+num(.8+.21*easeOut-.01*settle)+')"')
 let b=halo(2,1,44,37,'sky',.9)+halo(-2,0,37,32,'lit',.19+.22*pulse)
 const qscale=.076
 b+=G('<path d="'+quill+'" fill-rule="evenodd" fill="#0b305b" opacity=".7"/>','transform="translate(0 1.15) scale('+qscale+') translate(-650 -620)"')
 b+=brand(qscale)
 b+=G('<path d="'+quill+'" fill-rule="evenodd" fill="none" stroke="#e8ffff" stroke-width="7" stroke-linecap="round" stroke-opacity=".8"/>','transform="scale('+qscale+') translate(-650 -620)"')
 b+=path('M-25.4 28 C-12.5 10 -.9 -4 14.7 -14.5','#d8fdff',.61,.60)
 b+=halo(23.8,-27.5,14,14,'aqua',.34+.53*pulse)+star(24.8,-28.2,3.1+4*pulse,'#fff3c9',.95)
 b+=star(-21,13,1.5+2.4*pulse,'#ddfaff')
 const flutter=Math.sin(settle*Math.PI),x=-2+15*(1-settle)-10*flutter,y=-2-32*(1-settle)+3.8*flutter-1.0*S(.64,1.12,t)
 const angle=-19+22*settle+14*flutter-4*S(.51,1,t)
 a+=G(b,'opacity="'+num(S(.012,.16,t))+'" transform="translate('+num(x)+' '+num(y)+') rotate('+num(angle)+') scale('+num(.78+.22*settle)+' '+num(.86+.14*settle)+')"')
 for(let j=0;j<37;j++){
  const phase=j*110.17,px=Math.cos(phase)*(23+(j*11%32)+17*settle),py=Math.sin(phase)*(15+(j*17%23)+14*settle)-8
  const intensity=(.5+.5*Math.sin(phase+t*9))**2*S(.06,.36,t)*(1-S(.57,1.04,t))
  a+=dot(px,py,.45+.7*(j%5/4),j%5?'#b5f7ff':'#ffdf8f',.86*intensity)
  if(j===3||j===16||j===21)a+=star(px,py,3.9,'#dcf7ff',intensity)
 }
 const confirm=S(.31,.535,t),pop=confirm+.14*Math.sin(Math.PI*confirm)
 if(pop>.001) {
  let ok=halo(0,0,28,28,'ember',.22+.43*pulse)+dot(0,0,13.2,'#0c2649')+dot(0,0,11.6,url('gilt'))
  ok+=path('M-5.3 .1 L-1.6 3.7 L5.7 -4','#173353',2.55)
  a+=G(ok,'transform="translate(51 31) scale('+num(pop)+')"')
 }
 return G(a,'opacity="'+num(appear*(1-fall))+'" transform="translate(0 '+num(-15+8*(1-easeOut)-6*fall)+') scale('+num(1-.065*fall)+')"')+caption(0,54,t,lang==='en')
}

function offMark(){
 const c='#d4e5f0'
 let a='<rect x="-8.9" y="-6.65" width="17.8" height="11.95" rx="2.16" stroke="'+c+'" stroke-width="1.52" fill="none"/>'
 a+=path('M-3.4 8 H3.4 M0 5.6 V7.5',c,1.56)
 a+=path('M-7.5 -9 L8.5 8.3','#1b293a',4.45)
 return a+path('M-7.5 -9 L8.5 8.3','#f1f8ff',1.87)
}
function offCaption(x,y,t,english,mini=false) {
 const appear=S(.0,.115,t),leave=S(1.01,1.31,t)
 const label=captionText(english,'已关闭监控','Monitoring off',mini?0:10,'#f4f8fd')
 const half=english?(mini?70:82):(mini?59:68)
 const chip='<rect x="-'+half+'" y="-17.5" width="'+(half*2)+'" height="35" rx="17.5" stroke="#a6c2d4" stroke-opacity=".53" stroke-width=".85" fill="#0c1a2c" fill-opacity=".95"/>'
 return G(chip+(mini?'':G(offMark(),'transform="translate('+(english?-56:-44)+' 0) scale(.87)"'))+label,'opacity="'+num(appear*(1-leave))+'" transform="translate('+x+' '+num(y+(mini?0:3)*(1-appear)+2*leave)+')"')
}
function departure(t,lang='zh'){
 if(t>=1.32)return ''
 const appear=S(.0,.093,t),fold=S(.165,.545,t),recede=S(.518,.79,t)
 const grey=S(.04,.44,t),weight=1-S(.55,.92,t)
 const float=S(.06,.78,t),flutter=Math.sin(float*Math.PI)
 let c=halo(0,-9,147,98,'ink',.60*appear*weight)+halo(-3,-13,120,75,'aqua',.18*appear*weight)
 const w=60-4*fold-55.8*recede,h=39-38.55*fold
 const rx=Math.min(h*.7,14),x=w-rx,y=h-rx
 let pane=''
 if(fold<1){
   const box='<rect x="'+(-w)+'" y="'+(-h)+'" width="'+(w*2)+'" height="'+(h*2)+'" rx="'+rx+'"'
   pane=box+' fill="url(#pane)" stroke="#a8d6f2" stroke-width=".88" stroke-opacity=".62" fill-opacity="'+(1-grey*.8)+'"/>'
   pane+=box+' fill="#182e48" opacity="'+(grey*.68)+'"/>'
   const l=Math.min(24,w*.45),m=Math.min(21,h*.65)
   const d='M'+(-w)+' '+(-h+m)+' V'+(-y)+' Q'+(-w)+' '+(-h)+' '+(-x)+' '+(-h)+' H'+(-w+l)
   for(const i of [-1,1])for(const j of [-1,1]){
    const edge=path(d,'#7cbdf8',6,.095)+path(d,'#b1ddfe',1.95,.82)+path(d,'#f1faff',.9,1)
    pane+=G(edge+halo(-x-4,-y-3,21,16,'aqua',.24*(1-grey)),'transform="scale('+i+' '+j+')"')
   }
   pane+=G(path('M-52 0 H52',url('rim'),1.1,.97),'opacity="'+num(S(.31,.49,t))+'"')
 }
 const line=S(.405,.546,t)*(1-S(.67,.81,t))
 if(line>.001){
  const d='M'+(-w)+' 0 H'+w
  pane+=path(d,'#91d3ff',6,.14*line)+path(d,'#c6ebff',1.8,.92*line)+path(d,'#faffff',.76,line)
  for(let j of [-1,1])pane+=halo(w*j,0,16,9,'lit',line*.52)
 }
 let bottom=11+11*fold
 c+=G(pane,'opacity="'+num(appear)+'" transform="translate(0 '+num(-15+bottom*fold)+')"')
 const tail=S(.55,.77,t)*(1-S(.78,.995,t))
 c+=G(halo(0,7,15,13,'lit',.7)+star(0,7,4.6,'#d3edff'),'opacity="'+num(tail)+'"')
 const gust=1-S(.39,.82,t)
 if(gust>0){
   const x=-2-8*flutter+45*float, y=-17-48*float+3*Math.sin(float*2*Math.PI)
   const rot=1-17*flutter+16*float,scale=.076*(1-.58*float)
   const q=G('<path d="'+quill+'" fill-rule="evenodd" fill="#03223e" opacity=".52"/>','transform="translate(0 1.4) scale('+scale+') translate(-650 -620)"')+brand(scale)
   let b=halo(0,0,52,41,'sky',.49)+halo(-3,1,35,33,'lit',.22)+q
   b+=star(334*scale,-386*scale,2.85,'#fffad9',1-float)
   c+=G(b,'opacity="'+num(appear*gust)+'" transform="translate('+num(x)+' '+num(y)+') rotate('+num(rot)+')"')
 }
 for(let i=0;i<31;i++){
   let v=(i*.61803399)%1, delay=.1+v*.255
   const a=clamp((t-delay)/(.49+.18*v))
   if(!a||a===1)continue
   const phase=i*104.928
   let x=(v-.5)*62 + (7+i%6)*Math.sin(phase+4*a)+a*(24+i%13)
   let y=-14-(v-.5)*45 + Math.sin(phase)*9 -a*(22+i%8*4)
   const intensity=Math.sin(a*Math.PI)**1.5*(.67+.28*Math.cos(phase+15*a))
   c+=dot(x,y,.44+i%4*.24,i%7?'#c3edff':'#fff0bd',intensity)
   if(i%9===0)c+=star(x,y,3.7,'#dbf1ff',intensity)
 }
 return c+offCaption(0,54-15*S(.47,.92,t),t,lang==='en')
}

module.exports = { permission, departure, emblem, defs, G, S }
