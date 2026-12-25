'use strict';
const test=require('node:test'),assert=require('node:assert/strict');
const {voltageCeiling,hayDaviesFactor,extraNormal}=require('../scripts/physik_shadow.cjs');
const {run,trimWeather,bounds}=require('../scripts/diag_physik.cjs');
const close=(a,b,tol=1e-8)=>assert.ok(Math.abs(a-b)<=tol,`${a} != ${b}`);
test('Ideal common current allows all balanced module power',()=>{
 close(voltageCeiling(Array(24).fill(200),Array(24).fill(80),750),4800);
});
test('Uneven irradiance with voltage ceiling: analytic breakpoint',()=>{
 close(voltageCeiling([...Array(8).fill(200),...Array(16).fill(10)],Array(24).fill(80),750),750*160/110,1e-7);
});
test('Fixed voltage impossible even in ideal model; invalid input rejected',()=>{
 assert.equal(voltageCeiling([200,200],[80,80],750),0);
 assert.equal(voltageCeiling([0,0],[80,80],100),0);
 assert.throws(()=>voltageCeiling([-1],[80],750));
});
test('Ceiling cannot exceed available power and cannot decrease with additional power',()=>{
 for(let n=1;n<30;n++){
  const p=Array.from({length:24},(_,i)=>(i*n%23)*17),v=p.map(()=>80);
  const a=voltageCeiling(p,v,750),b=voltageCeiling(p.map((x,i)=>x+(i%2===0?10:0)),v,750);
  assert.ok(a>=0&&a<=p.reduce((x,y)=>x+y,0)+1e-8&&b>=a-1e-8);
 }
});
test('Diffuse model: zero beam, visible horizontal, blocked sun, bounded low elevation and night',()=>{
 const e=extraNormal(Date.parse('2026-07-10T12:00Z')/1000);
 assert.ok(e>1300&&e<1420);
 const b={sky:1,incidence:.5,altitude:30,dni:e/2,extra:e,visible:1};
 close(hayDaviesFactor(b),1);
 close(hayDaviesFactor({...b,visible:0}),.5);
 close(hayDaviesFactor({...b,sky:.7,dni:0}),.7);
 assert.equal(hayDaviesFactor({...b,altitude:0}),0);
 assert.ok(hayDaviesFactor({...b,altitude:.00001})<10);
});
function fixture(day,rad=0){
 const [a,b]=bounds(day),h={time:[],direct_normal_irradiance:[],diffuse_radiation:[],shortwave_radiation:[],temperature_2m:[]};
 for(let t=a+3600;t<=b;t+=3600){h.time.push(t);h.direct_normal_irradiance.push(rad);h.diffuse_radiation.push(rad/4);h.shortwave_radiation.push(rad);h.temperature_2m.push(15);}
 return {hourly:h};
}
test('Time coverage, night-only missing temperature, and missing daylight rejection',()=>{
 for(const [d,n] of [['2026-03-29',23],['2026-10-25',25],['2026-07-10',24]]){
  const w=fixture(d);assert.equal(trimWeather(w,d).hourly.time.length,n);
  w.hourly.temperature_2m[0]=null;assert.doesNotThrow(()=>trimWeather(w,d));
  w.hourly.diffuse_radiation[0]=1;assert.throws(()=>trimWeather(w,d),/temperature/);
  w.hourly.time.pop();assert.throws(()=>trimWeather(w,d),/cover/);
 }
});
test('Only independently verified darkness allows absent irradiance',()=>{
 const day='2026-07-10',w=fixture(day);
 w.hourly.diffuse_radiation[0]=null;
 assert.throws(()=>trimWeather(w,day),/irradiance/);
 assert.equal(trimWeather(w,day,()=>({alt:-5})).hourly.diffuse_radiation[0],0);
 assert.throws(()=>trimWeather(w,day,()=>({alt:1})),/irradiance/);
 assert.equal(w.hourly.diffuse_radiation[0],null);
});
test('Actual integrated core parity, night zeros, clipping and field sums',async()=>{
 const day='2026-07-10',w=fixture(day,1000);
 const out=await run({cases:[{id:'synthetic-high',day,weather:w}],variants:['baseline','age-0','terrain-only','hay-davies','wr3-voltage']});
 const c=out.cases[0],base=c.models.baseline;
 assert.equal(c.baselineParityExact,true);
 assert.equal(base.rows.length,288);
 assert.ok(base.kWh>0&&base.clippingKWh>0);
 assert.equal(base.rows[0][1],0);
 assert.equal(base.rows.at(-1)[1],0);
 close(base.byPanel.reduce((s,p)=>s+p.kWh,0),base.kWh);
 assert.ok(c.models['age-0'].kWh>=base.kWh);
 assert.ok(c.models['terrain-only'].kWh>=base.kWh-1e-8);
 assert.ok(c.models['wr3-voltage'].byInverter['wr-3']<=base.byInverter['wr-3']+1e-8);
 for(const [k,v] of Object.entries(base.byInverter))if(k!=='wr-3')close(c.models['wr3-voltage'].byInverter[k],v);
 assert.ok(c.radiationDiagnostics.discardedBelowHorizonDhiKWhM2>0);
});
