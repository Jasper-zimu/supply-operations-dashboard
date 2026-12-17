/* 日期筛选使用自然日；周标签按周一所在月份编号。 */
'use strict';
function addDate(dt,n){return new Date(Date.parse(dt+'T00:00:00Z')+n*86400000).toISOString().slice(0,10)}
function monday(dt){return addDate(dt,-((new Date(dt+'T00:00:00Z').getUTCDay()+6)%7))}
function weekLabel(start){return Number(start.slice(5,7))+'月W'+(Math.floor((Number(start.slice(8))-1)/7)+1)}
function monthEnd(month){return new Date(Date.UTC(Number(month.slice(0,4)),Number(month.slice(5)),0)).toISOString().slice(0,10)}
function todayInShanghai(){return new Intl.DateTimeFormat('sv-SE',{timeZone:'Asia/Shanghai',year:'numeric',month:'2-digit',day:'2-digit'}).format(new Date())}
function capDisplayRange(range,selected,today){return {start:range.start,end:[range.end,selected||today,today].sort()[0]}}
if(typeof module!=='undefined')module.exports={addDate,monday,weekLabel,monthEnd,todayInShanghai,capDisplayRange};
