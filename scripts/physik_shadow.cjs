'use strict';
// PV-003: pure offline diagnostic helpers. Never imported by the website.
const clamp=(v,a,b)=>Math.max(a,Math.min(b,v));
const finite=v=>typeof v==='number'&&Number.isFinite(v);

// Ideal power upper bound at a fixed DC string voltage with a common current.
// No optimizer/inverter efficiency, minimum voltage, startup, current limit or
// electrical response of partially shaded module substrings is modelled.
function voltageCeiling(powerW,maxV,busV){
  if(!Array.isArray(powerW)||!Array.isArray(maxV)||powerW.length!==maxV.length||
     !powerW.length||!finite(busV)||busV<=0||
     powerW.some(p=>!finite(p)||p<0)||maxV.some(v=>!finite(v)||v<=0))
    throw Error('Invalid fixed-string parameters');
  const sum=powerW.reduce((s,p)=>s+p,0);
  if(!sum||powerW.reduce((s,p,i)=>s+(p>0?maxV[i]:0),0)<busV)return 0;
  let lo=0,hi=sum/busV;
  function feasible(i){
    return powerW.reduce((s,p,k)=>s+Math.min(p/i,maxV[k]),0)>=busV-1e-10;
  }
  if(feasible(hi))return sum;
  for(let i=0;i<55;i++){
    const m=(lo+hi)/2;
    if(feasible(m))lo=m;else hi=m;
  }
  return Math.min(sum,busV*lo);
}
// Hay-Davies style decomposition: isotropic sky + circumsolar contribution.
// Conservative 5° elevation floor for projection (a declared sensitivity,
// NOT an empirically validated site parameter); no horizon brightening term.
function hayDaviesFactor({sky,incidence,altitude,dni,extra,visible}){
  if([sky,incidence,altitude,dni,extra,visible].some(v=>!finite(v))||
     sky<0||incidence<0||dni<0||extra<=0||visible<0||visible>1)
    throw Error('Invalid diffuse parameters');
  if(altitude<=0)return 0;
  const a=clamp(dni/extra,0,1);
  const projection=incidence/Math.max(Math.sin(5*Math.PI/180),Math.sin(altitude*Math.PI/180));
  return (1-a)*sky+a*projection*visible;
}
function extraNormal(epoch){
  const d=new Date(epoch*1000),n=(Date.UTC(d.getUTCFullYear(),d.getUTCMonth(),d.getUTCDate())-Date.UTC(d.getUTCFullYear(),0,1))/86400000+1;
  return 1361*(1+.033*Math.cos(2*Math.PI*n/365));
}
module.exports={voltageCeiling,hayDaviesFactor,extraNormal};
