'use strict';
// PV-003 read-only shadow replay. No production calculation or archive modified.
// Usage: node scripts/diag_physik.cjs < cases.json > private-result.json
const fs=require('node:fs'),path=require('node:path'),vm=require('node:vm');
const {webcrypto,createHash}=require('node:crypto');
const H=require('./physik_shadow.cjs');
const root=path.join(__dirname,'..'),read=name=>fs.readFileSync(path.join(root,name),'utf8');
const sha=s=>createHash('sha256').update(s).digest('hex');
const TZ='Europe/Berlin';
const key=t=>new Intl.DateTimeFormat('sv-SE',{timeZone:TZ,year:'numeric',month:'2-digit',day:'2-digit'}).format(new Date(t*1000));
function bounds(day){
  if(!/^\d{4}-\d{2}-\d{2}$/.test(day)||!Number.isFinite(Date.parse(day)))throw Error('Invalid target day');
  const noon=Date.parse(day+'T12:00:00Z')/1000;
  const starts=[];
  for(let t=noon-18*3600;t<=noon+36*3600;t+=3600)if(key(t)!==key(t-3600))starts.push(t);
  const start=starts.find(t=>key(t)===day);
  const end=starts.find(t=>t>start);
  if(!Number.isFinite(start)||!Number.isFinite(end))throw Error('Day boundary missing');
  return [start,end];
}
const RAD=['direct_normal_irradiance','diffuse_radiation','shortwave_radiation'];
const num=v=>typeof v==='number'&&Number.isFinite(v);
function trimWeather(weather,day,sunAt){
  const [start,end]=bounds(day),out={};
  for(const [name,step] of [['hourly',3600],['minutely_15',900]]){
    const src=weather?.[name];
    if(!Array.isArray(src?.time)){if(name==='hourly')throw Error('Hourly source missing');continue;}
    const idx=src.time.flatMap((t,i)=>t>start&&t<=end?[i]:[]);
    if(idx.length!==new Set(idx.map(i=>src.time[i])).size||idx.some(i=>!num(src.time[i])||(src.time[i]-start)%step))
      throw Error('Duplicate or malformed source timestamps');
    out[name]=Object.fromEntries(Object.entries(src).filter(([,v])=>Array.isArray(v)).map(([k,v])=>[k,idx.map(i=>v[i])]));
  }
  const h=out.hourly,q=out.minutely_15,quarters=new Map((q?.time||[]).map((t,i)=>[t,i]));
  if(h.time.length!==(end-start)/3600||h.time.some((t,i)=>t!==start+(i+1)*3600))
    throw Error('Hourly source does not cover target day');
  for(let i=0;i<h.time.length;i++){
    const ids=[0,1,2,3].map(j=>quarters.get(h.time[i]-2700+j*900));
    const valid=(s,k)=>RAD.every(f=>num(s?.[f]?.[k])&&s[f][k]>=0);
    const quarterReady=ids.every(k=>k!==undefined&&valid(q,k));
    if(!quarterReady&&!valid(h,i)){
      // Only a geometrically verified full astronomical night may supply
      // physical zeros for absent radiation; never fill a daylight gap.
      const whollyDark=sunAt&&Array.from({length:61},(_,m)=>h.time[i]-3600+60*m).every(t=>sunAt(t).alt<0);
      if(!whollyDark)throw Error('Missing irradiance, no complete fallback');
      for(const f of RAD){
        if(!Array.isArray(h[f]))h[f]=Array(h.time.length).fill(null);
        if(h[f][i]===null||h[f][i]===undefined)h[f][i]=0;
      }
      if(!valid(h,i))throw Error('Invalid irradiance');
    }
    if(!num(h.temperature_2m?.[i])){
      const lit=(series,k)=>RAD.some(f=>series[f][k]>0);
      if(quarterReady?ids.some(k=>lit(q,k)&&!num(q.temperature_2m?.[k])):lit(h,i))throw Error('Missing temperature with nonzero radiation');
    }
  }
  return out;
}
function replaceOne(s,a,b){
  if(s.split(a).length!==2)throw Error('Physics source changed: diagnostic anchor '+a.slice(0,100));
  return s.replace(a,b);
}
const VARIANTS=['baseline','age-0.5','age-0','terrain-only','near-plus-1deg','near-minus-1deg','without-dni','without-dhi','hay-davies','wr3-voltage','temp-15','temp-30'];
function instrument(raw){
  let s=raw;
  s=replaceOne(s,'const minuteBase=[],minuteShaded=[];','const minuteBase=[],minuteShaded=[]; const perModule=[];');
  s=replaceOne(s,'const gtOpen=dni*incidence+(openSun?dhi:0)*factors[j].open+reflected;',
    'const diffuse=(sky,vis)=>variant==="hay-davies"?H.hayDaviesFactor({sky,incidence,altitude:sun.alt,dni,extra:H.extraNormal(ts),visible:vis}):sky; const gtOpen=dni*incidence+(openSun?dhi:0)*diffuse(factors[j].open,1)+reflected;');
  s=replaceOne(s,'(openSun?dhi:0)*factors[j].shaded+reflected','(openSun?dhi:0)*diffuse(factors[j].shaded,Number(terrainVisible))+reflected');
  s=replaceOne(s,'const cellTemp=temp+gt/800*20;', 'const cellTemp=temp+gt/800*(variant==="temp-15"?15:variant==="temp-30"?30:20);');
  s=replaceOne(s,'(openSun?dhi:0)*nearShadeFactors[j][k]+reflected','(openSun?dhi:0)*diffuse(nearShadeFactors[j][k],fraction)+reflected');
  // p.kwp includes the whole field; nearWeights normalize actual module Wp.
  s=replaceOne(s,'return total+modelPower(gtNear,aging[j].samples[k])*nearWeights[j][k];',
    'const w=modelPower(gtNear,aging[j].samples[k])*nearWeights[j][k]; (perModule[j]??=[]).push(w*1000); return total+w;');
  s=replaceOne(s,'minuteShaded[j]=powerPerSample;',
    'minuteShaded[j]=powerPerSample; if(variant==="wr3-voltage"&&p.inverterId==="wr-3"){ if(perModule[j].length!==24||p.geo.modulePositions.some(m=>!m.id.startsWith("3.1.")))throw Error("WR3 diagnostic scope changed"); minuteShaded[j]=H.voltageCeiling(perModule[j],perModule[j].map(()=>80),750)/1000; }');
  return s;
}
async function loadCore(patched){
  const scope={crypto:webcrypto,TextEncoder,TextDecoder,H};
  scope.window=scope;
  vm.createContext(scope);
  for(const f of ['inverters.js','central-config.js','near-area.js'])vm.runInContext(read(f),scope,{filename:f});
  const html=read('index.html');
  const from=html.indexOf("'use strict';",html.indexOf('<script src="./near-area.js'));
  const to=html.indexOf('function renderProductionWindow(day)',from);
  const after=html.match(/^function dayAfter\(.*$/m)?.[0];
  const version=html.match(/<title>[^<]*\b(V[\d.]+)<\/title>/)?.[1];
  if(from<0||to<=from||!after||!version)throw Error('Cannot locate physics core');
  const source=html.slice(from,to);
  vm.runInContext((patched?instrument(source):source)+'\n'+after+`
    let variant='baseline';
    globalThis.prepareSun=b=>{state={lat:b.config.location.latitude,lon:b.config.location.longitude};globalThis.sunAt=solarPosition;};
    globalThis.replay=(bundle,day,input,choice)=>{
      variant=choice;
      centralBundle=JSON.parse(JSON.stringify(bundle));
      const c=centralBundle.config;
      if(choice==='age-0.5'||choice==='age-0'){
        const rate=choice==='age-0'?0:.5;
        for(const p of c.panels){if(p.commissionedOn)p.annualDegradationPct=rate;for(const g of p.moduleGroups||[])if(g.commissionedOn)g.annualDegradationPct=rate;}
      }
      state={lat:c.location.latitude,lon:c.location.longitude,panels:c.panels,inverters:c.inverters,albedo:c.albedo,roofHeight:c.location.roofHeightM};
      horizon=centralBundle.horizon.points;
      nearData=choice==='terrain-only'?null:centralBundle.near;
      if(choice==='near-plus-1deg'||choice==='near-minus-1deg'){
        const shift=choice==='near-plus-1deg'?1:-1;
        const transform=a=>a.map(v=>clamp(v+shift,0,88.9));
        for(const p of nearData.panelProfiles){p.samples=p.samples.map(transform);if(p.areaSamples)p.areaSamples=p.areaSamples.map(m=>m?m.map(transform):null);}
      }
      initNearFactors();
      const weather=JSON.parse(JSON.stringify(input));
      if(choice==='without-dni'||choice==='without-dhi'){
        const field=choice==='without-dni'?'direct_normal_irradiance':'diffuse_radiation';
        for(const name of ['hourly','minutely_15'])if(weather[name]?.[field])weather[name][field]=weather[name][field].map(v=>v==null?v:0);
      }
      const result=calculateWeather(weather);
      globalThis.sunAt=solarPosition;
      return result.rows.filter(r=>r.day===day);
    };
  `,scope,{filename:'index.html'});
  const bundle=await scope.SolarCentral.verifyBundle(read('anlagenkonfiguration.json'),read('horizontprofil.json'),read('nahverschattung.json'));
  scope.prepareSun(bundle);
  return {version,bundle,sourceHash:sha(source),run:(day,input,choice)=>scope.replay(bundle,day,input,choice),sunAt:t=>scope.sunAt(t)};
}
function radiationDiagnostics(weather,sunAt){
  const h=weather.hourly,q=weather.minutely_15,lookup=new Map((q?.time||[]).map((t,i)=>[t,i]));
  let dhi=0,dhiAbove=0,ghi=0,approxBeam=0,absoluteClosure=0,daylightMinutes=0,lowSunDhi=0;
  const valid=i=>i!==undefined&&RAD.every(f=>num(q?.[f]?.[i])&&q[f][i]>=0);
  for(let i=0;i<h.time.length;i++){
    const ids=[0,1,2,3].map(j=>lookup.get(h.time[i]-2700+900*j)),use15=ids.every(valid);
    const step=use15?900:3600;
    for(let n=0;n<3600;n+=step){
      const series=use15?q:h,k=use15?ids[n/900]:i;
      const d=series.diffuse_radiation[k],g=series.shortwave_radiation[k],dn=series.direct_normal_irradiance[k];
      let sin=0,above=0,low=0;
      for(let m=30;m<step;m+=60){
        const alt=sunAt(h.time[i]-3600+n+m).alt;
        if(alt>0){sin+=Math.sin(alt*Math.PI/180);above++;if(alt<10)low++;}
      }
      const horizontal=dn*sin/(step/60),scale=step/3600000;
      dhi+=d*scale;dhiAbove+=d*above/60000;ghi+=g*scale;approxBeam+=horizontal*scale;
      absoluteClosure+=Math.abs(g-d-horizontal)*scale;
      daylightMinutes+=above;lowSunDhi+=d*low/60000;
    }
  }
  return {dhiKWhM2:dhi,allocatedAboveHorizonDhiKWhM2:dhiAbove,discardedBelowHorizonDhiKWhM2:dhi-dhiAbove,
    ghiKWhM2:ghi,approxHorizontalBeamKWhM2:approxBeam,approxAbsoluteClosureKWhM2:absoluteClosure,daylightMinutes,lowSunDhiKWhM2:lowSunDhi};
}
function summarize(rows,bundle,day,includeRows){
  const [start,end]=bounds(day);
  if(rows.length!==(end-start)/300||rows.some((r,i)=>r.ts!==start+150+300*i||!num(r.power)||r.power<0))
    throw Error('Incomplete or invalid replay');
  const panels=bundle.config.panels.map(p=>({id:p.id,name:p.name,inverterId:p.inverterId}));
  let kWh=0,openKWh=0,clippingKWh=0,peakKW=0;
  const byPanel=panels.map(p=>({...p,kWh:0})),byInverter={};
  for(const r of rows){
    if(r.byPanel.some(p=>!num(p.power)||p.power<0)||Math.abs(r.byPanel.reduce((s,p)=>s+p.power,0)-r.power)>1e-8)throw Error('Field totals inconsistent');
    kWh+=r.power/12;openKWh+=r.base/12;clippingKWh+=r.clipping/12;peakKW=Math.max(peakKW,r.power);
    r.byPanel.forEach((v,i)=>{byPanel[i].kWh+=v.power/12;});
  }
  byPanel.forEach(p=>byInverter[p.inverterId]=(byInverter[p.inverterId]||0)+p.kWh);
  // A fixed threshold is for comparison of predicted curves, not a sensor
  // detection threshold. No timing metric is asserted for missing measurements.
  const positive=rows.filter(r=>r.power>=.05);
  const result={kWh,openKWh,clippingKWh,peakKW,byPanel,byInverter,first50W:positive[0]?.ts??null,last50W:positive.at(-1)?.ts??null};
  if(includeRows)result.rows=rows.map(r=>[r.ts,r.power,...r.byPanel.map(p=>p.power),r.clipping]);
  return result;
}
async function run(input){
  if(!Array.isArray(input.cases)||!input.cases.length)throw Error('No cases');
  const variants=input.variants??VARIANTS;
  if(!Array.isArray(variants)||variants[0]!=='baseline'||new Set(variants).size!==variants.length||variants.some(v=>!VARIANTS.includes(v)))throw Error('Invalid variant list');
  const base=await loadCore(false),shadow=await loadCore(true);
  if(shadow.bundle.physicalHash!==base.bundle.physicalHash)throw Error('Bundle mismatch');
  const result={schema:1,modelVersion:base.version,configurationHash:base.bundle.configHash,physicalHash:base.bundle.physicalHash,coreSha256:base.sourceHash,variants,cases:[]};
  for(const item of input.cases){
    let weather;try{weather=trimWeather(item.weather,item.day,base.sunAt);}catch(e){throw Error(item.id+': '+e.message);}
    const ref=base.run(item.day,weather,'baseline'),control=shadow.run(item.day,weather,'baseline');
    if(ref.length!==control.length||ref.some((r,i)=>r.ts!==control[i].ts||r.power!==control[i].power||r.byPanel.some((p,j)=>p.power!==control[i].byPanel[j].power)))
      throw Error('Instrumented model is not identical to production');
    const output={id:item.id,day:item.day,weatherInputSha256:sha(JSON.stringify(item.weather)),baselineParityExact:true,radiationDiagnostics:radiationDiagnostics(weather,base.sunAt),models:{}};
    if(item.referenceRows!==undefined){
      if(item.referenceRows.length!==ref.length||item.referenceRows.some((x,i)=>x[0]!==ref[i].ts||!num(x[1])))throw Error('Original curve grid mismatch');
      output.originalMaxDifferenceKW=Math.max(...ref.map((r,i)=>Math.abs(r.power-item.referenceRows[i][1])));
      if(output.originalMaxDifferenceKW>1e-7)throw Error('Original raw curve not reproduced (legacy progressive curves cannot be used here)');
    }
    for(const choice of variants){
      const rows=choice==='baseline'?ref:shadow.run(item.day,weather,choice);
      output.models[choice]=summarize(rows,base.bundle,item.day,input.includeRows!==false);
    }
    result.cases.push(output);
  }
  return result;
}
if(require.main===module)run(JSON.parse(fs.readFileSync(0,'utf8'))).then(r=>process.stdout.write(JSON.stringify(r))).catch(e=>{console.error(e.message);process.exitCode=1;});
module.exports={run,trimWeather,bounds,VARIANTS};
