'use strict';
const $ = id => document.getElementById(id);
const state = {config:null,books:[],page:1,pages:1,query:'',view:'library',selected:null,style:'natural',jobs:[],colabJobs:[],colabRunner:null,searchAbort:null,previewId:null,previewNonce:0,queueSignature:'',colabSignature:'',lastFocus:null,shelf:'all',genre:'',sort:'',minRating:0,length:'',era:'',series:'',tags:[],tagSuggestions:[],tagHighlight:-1,hideOwned:false,rawEditions:false,layout:(localStorage.getItem('booksmith-layout')==='detail'?'detail':'grid'),facets:null};
state.profiles=[];state.profile=null;state.profileBase=null;state.dictionary=null;state.bookNonce=0;state.chapterNonce=0;
const escapeHTML = value => String(value ?? '').replace(/[&<>"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
const fmt = value => Number(value||0).toLocaleString();
const clock = sec => { if(!sec)return '';const mins=Math.max(1,Math.round(sec/60));return mins<60?`${mins} min`:`${Math.floor(mins/60)} hr ${mins%60} min`; };
const PALETTE = ['#d3d8bd','#d9c5a4','#b6c5b8','#d4c4b6','#b9c8cb','#d5d1b7'];
let toastTimer, searchTimer;

async function api(path, options={}) {
  const headers = {'Accept':'application/json',...(options.headers||{})};
  if(options.method && options.method!=='GET'){
    headers['Content-Type']='application/json';headers['X-Booksmith-Token']=state.config?.csrf||'';
  }
  const response = await fetch(path,{...options,headers});
  if(!response.ok){let data;try{data=await response.json();}catch{data={detail:'The library is unavailable. Try again shortly.'};}throw new Error(typeof data.detail==='string'?data.detail:'Check the narration options and try again.');}
  return response.json();
}
function toast(message,error=false){clearTimeout(toastTimer);$('toast').textContent=message;$('toast').classList.toggle('error',error);$('toast').classList.remove('hidden');toastTimer=setTimeout(()=>$('toast').classList.add('hidden'),6000);}
function coverMarkup(book){const color=PALETTE[Number(book.id||0)%PALETTE.length];return `<div class="cover-fallback" style="background:${color}">${escapeHTML(book.title)}</div>${book.cover?`<img src="${escapeHTML(book.cover)}" alt="" loading="lazy">`:''}`;}
document.addEventListener('error',event=>{if(event.target.tagName==='IMG'&&event.target.closest('.book-cover,.selected-cover,.job-cover'))event.target.remove();},true);

function syncNavActive(){
  $('nav-library')?.classList.toggle('active',state.view==='library'&&state.shelf!=='want_to_read');
  $('nav-basket')?.classList.toggle('active',state.view==='library'&&state.shelf==='want_to_read');
  $('nav-queue')?.classList.toggle('active',state.view==='queue');
  $('nav-auditions')?.classList.toggle('active',state.view==='auditions');
  if($('breadcrumb'))$('breadcrumb').textContent=state.view==='library'?(state.shelf==='want_to_read'?'WANT TO READ BASKET':'YOUR LIBRARY'):state.view==='auditions'?'VOICE AUDITIONS':'CONVERSIONS';
}
function setView(view){if(state.view!==view)document.querySelectorAll('audio').forEach(a=>a.pause());state.view=view;$('library-view').classList.toggle('hidden',view!=='library');$('queue-view').classList.toggle('hidden',view!=='queue');$('auditions-view').classList.toggle('hidden',view!=='auditions');syncNavActive();history.replaceState(null,'',view==='library'?location.pathname:'#'+view);if(view==='queue')renderJobs();if(view==='auditions')loadAuditions();window.scrollTo({top:0,behavior:'instant'});}
document.addEventListener('click',e=>{const target=e.target.closest('[data-view]');if(!target)return;if(target.dataset.view==='library'&&target.id==='nav-library'&&state.shelf==='want_to_read'){state.shelf='all';state.page=1;setView('library');loadBooks();return;}setView(target.dataset.view);});
$('nav-basket')?.addEventListener('click',()=>{state.shelf='want_to_read';state.page=1;setView('library');loadBooks();loadFacets();});

const fmtCompact = n => { const v=Number(n||0); return v>=1000?(v>=10000?Math.round(v/1000)+'k':(v/1000).toFixed(1).replace(/\.0$/,'')+'k'):String(v); };
const fmtHours = h => { if(!h)return ''; return h<1?'<1h':`~${h<10?Number(h).toFixed(1).replace(/\.0$/,''):Math.round(h)}h`; };
const fmtSeriesIdx = i => { if(i===null||i===undefined||i==='')return ''; const n=Number(i); return Number.isFinite(n)?' #'+String(Number.isInteger(n)?n:Number(n.toFixed(1))):''; };
const SORT_LABELS = {'':'smart order',rating:'highest rated',popular:'most reviewed',recent:'recently added',priority:'priority picks',newest:'newest first',oldest:'oldest first',shortest:'shortest listen',longest:'longest listen',title:'title A–Z',author:'author A–Z',series:'series order'};

function statusClass(label){return label==='In Plex'?'plex':label==='Owned Audio'?'owned':label==='WantToRead'?'want':'grant';}
function isBookStarred(b){return Boolean(b&&((Number(b.want_to_read||0)>0)||(b.status_badges||[]).includes('WantToRead')));}
function starBarHTML(avg){
  const pct=Math.max(0,Math.min(100,(Number(avg||0)/5)*100));
  return `<span class="star-bar" style="--pct:${pct.toFixed(1)}%" aria-hidden="true"><span>★★★★★</span></span>`;
}
function statusPillsHTML(b, skipWant=false){
  const list=(b.status_badges||[]).filter(s=>!(skipWant&&s==='WantToRead')).slice(0,2);
  if(!list.length)return '';
  return `<div class="cover-badges-top">${list.map(s=>`<span class="status-pill ${statusClass(s)}">${escapeHTML(s)}</span>`).join('')}</div>`;
}
const RATING_SOURCES = {goodreads:'Goodreads',audible:'Audible',openlibrary:'Open Library',google:'Google Books',calibre:'Calibre'};
function ratingSourceLabel(src){return RATING_SOURCES[String(src||'').toLowerCase()]||'Community';}
function cardRatingRowHTML(b){
  if(!b.display_rating)return '';
  const score=Number(b.display_rating).toFixed(1);
  const isCal=b.rating_source==='calibre';
  const srcName=ratingSourceLabel(b.rating_source);
  const title=isCal?`${score}★ (Calibre rating)`:`${score}★ from ${fmt(b.rating_count)} ${srcName} ratings`;
  const suffix=b.rating_count>0?`<span class="rating-cnt">(${fmtCompact(b.rating_count)})</span>`:(isCal?'<span class="rating-cnt">(Calibre)</span>':'');
  return `<div class="card-rating-row${isCal?' calibre':''}" title="${escapeHTML(title)}">${starBarHTML(b.display_rating)}<span class="rating-score">${score}</span>${suffix}</div>`;
}
function detailRatingHTML(b){
  if(!b.display_rating)return '';
  const score=Number(b.display_rating).toFixed(1);
  const isCal=b.rating_source==='calibre';
  const srcName=ratingSourceLabel(b.rating_source);
  const extra=b.rating_count>0?` <span class="rsrc">(${fmt(b.rating_count)} ratings · ${srcName})</span>`:` <span class="rsrc">· ${srcName}</span>`;
  return `<span class="detail-rating${isCal?' calibre':''}" title="${escapeHTML(score+'★ · '+srcName)}">${starBarHTML(b.display_rating)}<span class="rating-score">${score}</span>${extra}</span>`;
}
function starButtonHTML(b, variant='grid'){
  const on=isBookStarred(b);
  const label=on?`Remove ${b.title} from WantToRead basket`:`Add ${b.title} to WantToRead basket`;
  if(variant==='detail'){
    return `<button type="button" class="star-toggle detail-star${on?' active':''}" data-star-book="${b.id}" aria-pressed="${on}" aria-label="${escapeHTML(label)}" title="${escapeHTML(label)}">${on?'★ WantToRead':'☆ Save'}</button>`;
  }
  return `<button type="button" class="star-toggle${on?' active':''}" data-star-book="${b.id}" aria-pressed="${on}" aria-label="${escapeHTML(label)}" title="${escapeHTML(label)}">${on?'★':'☆'}</button>`;
}
function bookCardHTML(b){
  const color=PALETTE[Number(b.id||0)%PALETTE.length];
  const metaParts=[];
  if(b.genre_label)metaParts.push(`<span class="meta-genre">${escapeHTML(b.genre_label)}</span>`);
  if(b.pub_year)metaParts.push(escapeHTML(String(b.pub_year)));
  if(b.estimated_hours)metaParts.push(escapeHTML(fmtHours(b.estimated_hours)));
  const seriesBtn=b.series?`<span class="card-series" role="button" tabindex="0" data-series="${escapeHTML(b.series)}" title="Filter to entire ${escapeHTML(b.series)} series">${escapeHTML(b.series)}${escapeHTML(fmtSeriesIdx(b.series_index))}</span>`:'';
  if(state.layout==='detail'){
    const badges=(b.status_badges||[]).filter(s=>s!=='WantToRead').map(s=>`<span class="status-pill ${statusClass(s)}">${escapeHTML(s)}</span>`).join('');
    return `<article class="book-card detail-card" role="button" tabindex="0" data-book="${b.id}" aria-label="Choose ${escapeHTML(b.title)} by ${escapeHTML(b.author)}"><div class="book-cover" style="--cover-color:${color}">${coverMarkup(b)}</div><div class="detail-body"><div class="detail-head-row"><span class="book-title">${escapeHTML(b.title)}</span>${starButtonHTML(b,'detail')}</div><span class="book-author">${escapeHTML(b.author)}</span><div class="detail-top-meta">${detailRatingHTML(b)}${badges}${seriesBtn}</div>${b.blurb?`<p class="detail-blurb">${escapeHTML(b.blurb)}</p>`:''}${renderInlineTags(b.tags,4)}<div class="detail-footer"><span>${metaParts.join(' · ')}</span><span>${escapeHTML((b.formats||[]).join(' · '))}</span></div></div></article>`;
  }
  return `<div class="book-card" role="button" tabindex="0" data-book="${b.id}" aria-label="Choose ${escapeHTML(b.title)} by ${escapeHTML(b.author)}"><div class="book-cover" style="--cover-color:${color}">${coverMarkup(b)}${statusPillsHTML(b,true)}${starButtonHTML(b,'grid')}</div><span class="book-title">${escapeHTML(b.title)}</span><span class="book-author">${escapeHTML(b.author)}</span>${cardRatingRowHTML(b)}${seriesBtn}<div class="card-meta-line">${metaParts.join(' · ')||escapeHTML((b.formats||[]).join(' · '))}</div></div>`;
}
const DEMOTED_TAGS = new Set(['fiction','general','non-fiction','nonfiction','novels','books','ebook','ebooks','english','literature','stories']);
function renderInlineTags(tags, limit=6){
  const list=(tags||[]).map(t=>String(t||'').trim()).filter(Boolean);
  if(!list.length)return '';
  const ranked=[...list].sort((a,b)=>(DEMOTED_TAGS.has(a.toLowerCase())?1:0)-(DEMOTED_TAGS.has(b.toLowerCase())?1:0)).slice(0,limit);
  return `<div class="detail-tags">${ranked.map(t=>{const on=state.tags.some(x=>x.toLowerCase()===t.toLowerCase());return `<span class="tag-pill ${on?'selected':''}" role="button" tabindex="0" data-tag="${escapeHTML(t)}" title="Filter by tag: ${escapeHTML(t)}">#${escapeHTML(t)}</span>`;}).join('')}</div>`;
}
function addTagFilter(tag){
  const clean=String(tag||'').trim();
  if(!clean)return;
  if(!state.tags.some(x=>x.toLowerCase()===clean.toLowerCase())){
    state.tags=[...state.tags,clean];
    state.page=1;
    loadBooks();
  }
  if($('tag-input'))$('tag-input').value='';
  closeTagDropdown();
}
function removeTagFilter(tag){
  const low=String(tag||'').toLowerCase();
  state.tags=state.tags.filter(x=>x.toLowerCase()!==low);
  state.page=1;
  loadBooks();
}
function closeTagDropdown(){
  const dd=$('tag-dropdown');if(dd)dd.classList.add('hidden');
  if($('tag-input'))$('tag-input').setAttribute('aria-expanded','false');
  state.tagHighlight=-1;
}
function renderTagDropdown(){
  const dd=$('tag-dropdown');if(!dd)return;
  if(!state.tagSuggestions.length){
    dd.innerHTML='<div class="tag-empty">No matching tags for the current filters.</div>';
  }else{
    dd.innerHTML=state.tagSuggestions.map((item,i)=>`<button type="button" class="tag-opt ${i===state.tagHighlight?'active':''}" role="option" data-pick-tag="${escapeHTML(item.tag)}"><span>#${escapeHTML(item.tag)}</span><span class="tcnt">${fmtCompact(item.count)}</span></button>`).join('');
  }
  dd.classList.remove('hidden');
  if($('tag-input'))$('tag-input').setAttribute('aria-expanded','true');
}
let tagTimer, tagAbort;
async function loadTagSuggestions(q=''){
  if(tagAbort)tagAbort.abort();tagAbort=new AbortController();
  const params=new URLSearchParams({
    q:q.trim(),convertible:String($('convertible-only').checked),
    shelf:state.shelf,genre:state.genre,min_rating:String(state.minRating||0),
    length:state.length,era:state.era,series:state.series,
    dedupe:String(!state.rawEditions),hide_owned:String(state.hideOwned),limit:'20',
  });
  state.tags.forEach(t=>params.append('tag',t));
  try{
    const data=await api('/api/books/tags?'+params.toString(),{signal:tagAbort.signal});
    state.tagSuggestions=data.items||[];
    state.tagHighlight=state.tagSuggestions.length?0:-1;
    renderTagDropdown();
  }catch(e){if(e.name!=='AbortError')closeTagDropdown();}
}
function renderActiveFilters(){
  const chips=[];
  if(state.shelf&&state.shelf!=='all')chips.push({k:'shelf',label:`Shelf: ${state.shelf.replace('_',' ')}`});
  if(state.genre){const g=state.facets?.genres?.find(x=>x.id===state.genre);chips.push({k:'genre',label:`Genre: ${g?g.label:state.genre}`});}
  if(state.series)chips.push({k:'series',label:`Series: ${state.series}`});
  state.tags.forEach(t=>chips.push({k:'tag',v:t,label:`#${t}`}));
  if(state.minRating>0)chips.push({k:'minRating',label:state.minRating<=0.5?'Rated only':`${state.minRating}★+`});
  if(state.length)chips.push({k:'length',label:`Length: ${state.length}`});
  if(state.era)chips.push({k:'era',label:`Era: ${state.era}`});
  if(state.hideOwned)chips.push({k:'hideOwned',label:'Hiding owned audio'});
  if(state.rawEditions)chips.push({k:'rawEditions',label:'Including duplicates'});
  if(state.query)chips.push({k:'query',label:`Search: "${state.query}"`});
  const el=$('active-filters');
  if(!el)return;
  if(!chips.length){el.classList.add('hidden');el.innerHTML='';return;}
  el.classList.remove('hidden');
  el.innerHTML=chips.map(c=>`<span class="filter-chip">${escapeHTML(c.label)}<button type="button" data-clear-filter="${c.k}" ${c.v?`data-clear-val="${escapeHTML(c.v)}"`:''} aria-label="Remove ${escapeHTML(c.label)}">×</button></span>`).join('')+'<button type="button" class="clear-chips" id="clear-all-chips">Clear all</button>';
}
function renderBasketBar(){
  const bar=$('basket-bar');
  if(!bar)return;
  const active=state.shelf==='want_to_read';
  bar.classList.toggle('hidden',!active);
  if(!active)return;
  const batch=state.facets?.basket_batch||{};
  const count=state.facets?.shelves?.want_to_read;
  const sum=$('basket-summary');
  const cbtn=$('basket-colab-btn');
  if(batch.running){
    const title=batch.current_title?` · ${batch.current_title}`:'';
    if(sum)sum.textContent=`Staging ${batch.done||0}/${batch.total||0} packets to Google Drive${title}…`;
    if(cbtn){cbtn.disabled=true;cbtn.textContent=`☁ Staging ${batch.done||0}/${batch.total||0}…`;}
  }else{
    if(sum){
      const n=count!==undefined?fmt(count):'Your';
      sum.textContent=`${n} books saved (synced with Calibre WantToRead). Stage a batch to Colab Ultra or queue on Local RTX.`;
    }
    if(cbtn){cbtn.disabled=false;cbtn.textContent='☁ Send batch to Colab Ultra';}
  }
}
function syncControlsFromState(){
  document.querySelectorAll('.shelf-tab').forEach(b=>{const on=b.dataset.shelf===state.shelf;b.classList.toggle('active',on);b.setAttribute('aria-selected',on?'true':'false');});
  document.querySelectorAll('.genre-pill').forEach(b=>b.classList.toggle('active',b.dataset.genre===state.genre));
  if($('sort-select'))$('sort-select').value=state.sort;
  if($('rating-select'))$('rating-select').value=String(state.minRating||0);
  if($('length-select'))$('length-select').value=state.length;
  if($('era-select'))$('era-select').value=state.era;
  if($('hide-owned'))$('hide-owned').checked=state.hideOwned;
  if($('raw-editions'))$('raw-editions').checked=state.rawEditions;
  if($('view-grid-btn')){$('view-grid-btn').classList.toggle('active',state.layout==='grid');$('view-grid-btn').setAttribute('aria-pressed',state.layout==='grid'?'true':'false');}
  if($('view-detail-btn')){$('view-detail-btn').classList.toggle('active',state.layout==='detail');$('view-detail-btn').setAttribute('aria-pressed',state.layout==='detail'?'true':'false');}
  $('book-grid').classList.toggle('detail-mode',state.layout==='detail');
  syncNavActive();
  renderBasketBar();
}
function resetAllFilters(){
  state.query='';if($('search-input'))$('search-input').value='';
  state.shelf='all';state.genre='';state.sort='';state.minRating=0;state.length='';state.era='';state.series='';state.tags=[];if($('tag-input'))$('tag-input').value='';closeTagDropdown();state.hideOwned=false;state.rawEditions=false;state.page=1;
  syncControlsFromState();loadFacets();loadBooks();
}
async function loadFacets(){
  try{
    const only=$('convertible-only').checked;
    const data=await api(`/api/books/facets?convertible=${only}&dedupe=${!state.rawEditions}&hide_owned=${state.hideOwned}`);
    state.facets=data;
    for(const [k,v] of Object.entries(data.shelves||{})){
      const el=$(`shelf-count-${k}`);if(el)el.textContent=fmtCompact(v);
    }
    if($('nav-basket-count')&&data.shelves?.want_to_read!==undefined){
      $('nav-basket-count').textContent=fmtCompact(data.shelves.want_to_read);
    }
    renderBasketBar();
    const gbar=$('genre-pills');
    if(gbar&&data.genres&&data.genres.length){
      gbar.innerHTML=`<button type="button" class="genre-pill ${state.genre===''?'active':''}" data-genre="">All genres</button>`+
        data.genres.map(g=>`<button type="button" class="genre-pill ${state.genre===g.id?'active':''}" data-genre="${escapeHTML(g.id)}">${escapeHTML(g.label)} <span>${fmtCompact(g.count)}</span></button>`).join('');
    }
    const ebtn=$('enrich-ratings-btn');
    if(ebtn&&data.ratings){
      const en=data.enrich||{};
      if(en.running){ebtn.textContent=`★ Fetching ratings (${en.processed}/${en.target})…`;ebtn.disabled=true;}
      else{ebtn.disabled=false;ebtn.textContent=data.ratings.community>0?`★ ${fmtCompact(data.ratings.community)} community ratings · Fetch more`:'★ Fetch community ratings';}
    }
    const sbtn=$('sync-ratings-btn');
    if(sbtn&&data.ratings){
      const sy=data.sync||{};
      const pending=Number(data.ratings.pending_calibre_sync||0);
      if(sy.running){
        const prog=sy.progress||{};
        const detail=sy.phase==='calibre'&&prog.total?` (${prog.done||0}/${prog.total})`:(sy.phase?` · ${sy.phase}`:'');
        sbtn.textContent=`↑ Syncing${detail}…`;sbtn.disabled=true;sbtn.classList.remove('has-pending');
      }else{
        sbtn.disabled=false;
        sbtn.classList.toggle('has-pending',pending>0);
        sbtn.textContent=pending>0?`↑ Sync ratings (${fmtCompact(pending)} new)`:'↑ Sync to Calibre / Plex / ABS';
      }
    }
  }catch{}
}
async function loadBooks(){
  if(state.searchAbort)state.searchAbort.abort();state.searchAbort=new AbortController();
  syncControlsFromState();renderActiveFilters();
  const page=state.page,only=$('convertible-only').checked;
  if(!state.books.length)$('book-grid').innerHTML=Array.from({length:12},()=>'<div class="skeleton skeleton-card"></div>').join('');
  const params=new URLSearchParams({
    q:state.query,page:String(page),convertible:String(only),
    shelf:state.shelf,genre:state.genre,sort:state.sort,
    min_rating:String(state.minRating||0),length:state.length,era:state.era,
    series:state.series,dedupe:String(!state.rawEditions),hide_owned:String(state.hideOwned),
    blurb:String(state.layout==='detail'),
  });
  state.tags.forEach(t=>params.append('tag',t));
  try{
    const data=await api('/api/books?'+params.toString(),{signal:state.searchAbort.signal});
    state.books=data.items;state.pages=data.pages;
    const scope=data.deduped?'unique works':(only?'supported editions':'books');
    const sortDesc=SORT_LABELS[state.sort]||(state.query?'best match':state.series?'series order':(state.shelf==='top_rated'||state.shelf==='unheard_gems'?'highest rated':'recently added'));
    $('results-label').textContent=`${fmt(data.total)} ${data.total===1?'book':scope} · ${sortDesc}`;
    $('book-grid').innerHTML=data.items.map(bookCardHTML).join('');
    $('library-empty').classList.toggle('hidden',data.items.length>0);$('page-label').textContent=`${page} / ${fmt(data.pages)}`;$('prev-page').disabled=page<=1;$('next-page').disabled=page>=data.pages;
  }catch(error){if(error.name==='AbortError')return;$('book-grid').innerHTML=`<div class="load-error">${escapeHTML(error.message)}</div>`;$('results-label').textContent='Could not load the collection.';}
}
$('search-form').addEventListener('submit',e=>{e.preventDefault();clearTimeout(searchTimer);state.query=$('search-input').value.trim();state.page=1;loadBooks();});
$('search-input').addEventListener('input',()=>{clearTimeout(searchTimer);searchTimer=setTimeout(()=>{state.query=$('search-input').value.trim();state.page=1;loadBooks();},280);});
$('convertible-only').addEventListener('change',()=>{state.page=1;loadFacets();loadBooks();});
$('shelf-tabs')?.addEventListener('click',e=>{const b=e.target.closest('[data-shelf]');if(!b)return;state.shelf=b.dataset.shelf;state.page=1;loadBooks();});
$('genre-pills')?.addEventListener('click',e=>{const b=e.target.closest('[data-genre]');if(!b)return;state.genre=b.dataset.genre;state.page=1;loadBooks();});
$('sort-select')?.addEventListener('change',e=>{state.sort=e.target.value;state.page=1;loadBooks();});
$('rating-select')?.addEventListener('change',e=>{state.minRating=Number(e.target.value)||0;state.page=1;loadBooks();});
$('length-select')?.addEventListener('change',e=>{state.length=e.target.value;state.page=1;loadBooks();});
$('era-select')?.addEventListener('change',e=>{state.era=e.target.value;state.page=1;loadBooks();});
$('hide-owned')?.addEventListener('change',e=>{state.hideOwned=e.target.checked;state.page=1;loadFacets();loadBooks();});
$('raw-editions')?.addEventListener('change',e=>{state.rawEditions=e.target.checked;state.page=1;loadFacets();loadBooks();});
document.querySelectorAll('[data-layout]').forEach(b=>b.addEventListener('click',()=>{state.layout=b.dataset.layout;try{localStorage.setItem('booksmith-layout',state.layout);}catch{}loadBooks();}));
$('active-filters')?.addEventListener('click',e=>{
  if(e.target.id==='clear-all-chips'){resetAllFilters();return;}
  const btn=e.target.closest('[data-clear-filter]');if(!btn)return;
  const k=btn.dataset.clearFilter;
  if(k==='tag'){removeTagFilter(btn.dataset.clearVal||'');return;}if(k==='shelf')state.shelf='all';else if(k==='minRating')state.minRating=0;else if(k==='hideOwned')state.hideOwned=false;else if(k==='rawEditions')state.rawEditions=false;else if(k==='query'){state.query='';$('search-input').value='';}else state[k]='';
  state.page=1;loadFacets();loadBooks();
});
$('clear-empty-filters')?.addEventListener('click',resetAllFilters);
$('tag-input')?.addEventListener('focus',()=>loadTagSuggestions($('tag-input').value));
$('tag-input')?.addEventListener('input',()=>{clearTimeout(tagTimer);tagTimer=setTimeout(()=>loadTagSuggestions($('tag-input').value),140);});
$('tag-input')?.addEventListener('keydown',e=>{
  if(e.key==='ArrowDown'){e.preventDefault();if(state.tagSuggestions.length){state.tagHighlight=(state.tagHighlight+1)%state.tagSuggestions.length;renderTagDropdown();}}
  else if(e.key==='ArrowUp'){e.preventDefault();if(state.tagSuggestions.length){state.tagHighlight=(state.tagHighlight-1+state.tagSuggestions.length)%state.tagSuggestions.length;renderTagDropdown();}}
  else if(e.key==='Enter'){e.preventDefault();const pick=state.tagSuggestions[state.tagHighlight]||state.tagSuggestions[0];if(pick)addTagFilter(pick.tag);}
  else if(e.key==='Escape'){closeTagDropdown();$('tag-input').blur();}
});
$('tag-dropdown')?.addEventListener('mousedown',e=>{const b=e.target.closest('[data-pick-tag]');if(b){e.preventDefault();addTagFilter(b.dataset.pickTag);}});
document.addEventListener('click',e=>{if(!e.target.closest('#tag-picker'))closeTagDropdown();});
$('drawer-tags')?.addEventListener('click',e=>{const tb=e.target.closest('[data-tag]');if(!tb)return;closeDrawer();addTagFilter(tb.dataset.tag);});
$('surprise-btn')?.addEventListener('click',async()=>{
  const btn=$('surprise-btn');btn.disabled=true;btn.textContent='✦ Picking…';
  try{
    const params=new URLSearchParams({convertible:String($('convertible-only').checked),shelf:state.shelf,genre:state.genre,min_rating:String(state.minRating||3.5),length:state.length,era:state.era,dedupe:String(!state.rawEditions),hide_owned:String(true)});state.tags.forEach(t=>params.append('tag',t));
    const pick=await api('/api/books/surprise?'+params.toString());
    toast(`Picked "${pick.title}" by ${pick.author}`);
    selectBook(pick.id);
  }catch(e){toast(e.message,true);}finally{btn.disabled=false;btn.textContent='✦ Surprise me';}
});
$('enrich-ratings-btn')?.addEventListener('click',async()=>{
  const btn=$('enrich-ratings-btn');btn.disabled=true;btn.textContent='★ Starting…';
  try{
    await api('/api/catalogue/enrich-ratings?limit=600',{method:'POST',body:'{}'});
    toast('Fetching high-liquidity ratings from Goodreads & Audible (plus Open Library page counts) in the background…');
    const iv=setInterval(async()=>{await loadFacets();if(!state.facets?.enrich?.running){clearInterval(iv);loadBooks();}},3000);
  }catch(e){toast(e.message,true);btn.disabled=false;}
});
$('sync-ratings-btn')?.addEventListener('click',async()=>{
  const btn=$('sync-ratings-btn');btn.disabled=true;btn.textContent='↑ Backing up & syncing…';
  try{
    await api('/api/catalogue/sync-ratings?limit=500',{method:'POST',body:'{}'});
    toast('Backing up Calibre metadata.db and syncing ratings to Calibre, Audiobookshelf & Plex…');
    const iv=setInterval(async()=>{
      await loadFacets();
      const sy=state.facets?.sync;
      if(sy&&!sy.running){
        clearInterval(iv);
        if(sy.error){toast('Ratings sync failed: '+sy.error,true);}
        else{
          const r=sy.last_result||{};
          const cal=r.calibre?.updated||0,abs=(r.audiobookshelf?.updated||0)+(r.audiobookshelf?.created||0),plx=r.plex?.updated||0;
          toast(`Ratings synced: ${fmt(cal)} Calibre · ${fmt(abs)} ABS · ${fmt(plx)} Plex.`);
        }
        loadBooks();
      }
    },2500);
  }catch(e){toast(e.message,true);btn.disabled=false;}
});
$('prev-page').addEventListener('click',()=>{state.page--;loadBooks();$('shelf-tabs')?.scrollIntoView({block:'start'});});
$('next-page').addEventListener('click',()=>{state.page++;loadBooks();$('shelf-tabs')?.scrollIntoView({block:'start'});});
$('refresh-catalogue').addEventListener('click',async()=>{const button=$('refresh-catalogue');button.disabled=true;button.textContent='Refreshing…';try{await api('/api/catalogue/refresh',{method:'POST',body:'{}'});await Promise.all([loadFacets(),loadBooks(),poll()]);toast('Your shelves are up to date.');}catch(e){toast(e.message,true);}finally{button.disabled=false;button.textContent='↻ Refresh shelves';}});

function selectedOptions(){const options={voice:$('voice').value,style:state.style,pace:Number($('pace').value),skip_notes:$('skip-notes').checked,skip_frontmatter:$('skip-frontmatter').checked};if($('paragraph-pauses').checked)Object.assign(options,{pause_mode:'paragraph',paragraph_pause:Number($('paragraph-pause').value),chapter_pause:Number($('chapter-pause').value)});if(state.profile?.options.pronunciations)options.pronunciations=state.profile.options.pronunciations;if(state.profile)Object.assign(options,{profile_id:state.profile.id,profile_revision:state.profile.revision});return options;}
function chapterOption(){return $('chapter-selection').value===''?{}:{chapter:Number($('chapter-selection').value)};}
function customSettings(){state.profile=null;$('reading-profile').value='';invalidatePreview();}
function applyOptions(options){if(state.config.voices.some(v=>v.id===options.voice))$('voice').value=options.voice;$('pace').value=options.pace||1;$('pace-label').textContent=Number($('pace').value).toFixed(2)+'×';$('skip-notes').checked=options.skip_notes!==false;$('skip-frontmatter').checked=options.skip_frontmatter!==false;$('paragraph-pauses').checked=options.pause_mode==='paragraph';$('paragraph-pause').value=options.paragraph_pause??.35;$('chapter-pause').value=options.chapter_pause??.9;setStyle(options.style||'natural',false);}
async function loadProfiles(){const data=await api('/api/profiles');state.profiles=data.items;$('reading-profile').innerHTML='<option value="">Custom settings</option>'+data.items.map(p=>`<option value="${p.id}">${escapeHTML(p.name)} · v${p.revision}</option>`).join('');if(state.profile)$('reading-profile').value=state.profile.id;}
async function loadChapters(){const b=state.selected;if(!b)return;const nonce=++state.chapterNonce;$('chapter-selection').disabled=true;$('chapter-selection').innerHTML='<option value="">Entire book</option>';try{const o=selectedOptions();const data=await api(`/api/books/${b.id}/chapters?skip_notes=${o.skip_notes}&skip_frontmatter=${o.skip_frontmatter}`);if(nonce!==state.chapterNonce||state.selected?.id!==b.id)return;$('chapter-selection').innerHTML='<option value="">Entire book</option>'+data.items.map(c=>`<option value="${c.index}">${escapeHTML(c.title)} · ${fmt(c.words)} words</option>`).join('');$('chapter-help').textContent=`${data.items.length} ${data.items.length===1?'chapter':'chapters/stories'}. Choose one for a short conversion.`;}catch(e){if(nonce===state.chapterNonce)$('chapter-help').textContent=e.message;}finally{if(nonce===state.chapterNonce)$('chapter-selection').disabled=false;}}
async function loadDictionary(){const b=state.selected;if(!b)return;state.dictionary=null;$('save-pronunciations').disabled=true;$('pronunciations').value='';const scope=$('dictionary-scope').value;try{const data=await api(`/api/books/${b.id}/pronunciations?scope=${scope}`);if(state.selected?.id!==b.id||$('dictionary-scope').value!==scope)return;state.dictionary={...data,book_id:b.id};$('pronunciations').value=data.entries.map(e=>`${e.word} = ${e.spoken}`).join('\n');$('save-pronunciations').disabled=false;}catch(e){toast(e.message,true);}}
function saveOptions(){try{localStorage.setItem('booksmith-options',JSON.stringify(selectedOptions()));}catch{}}
function invalidatePreview(){state.previewNonce++;state.previewId=null;$('preview-player').pause();$('preview-player').removeAttribute('src');$('preview-player').classList.add('hidden');$('preview-status').textContent='Hear a passage from the selected book or story.';$('preview-button').disabled=false;$('preview-button').textContent='▶ Preview this book';saveOptions();}
function setStyle(style,reset=true){state.style=style;document.querySelectorAll('.style-button').forEach(b=>b.classList.toggle('selected',b.dataset.style===style));$('style-help').textContent=state.config.styles.find(s=>s.id===style)?.description||'';if(reset)invalidatePreview();}
function syncDrawerStar(b){
  const btn=$('drawer-star-btn');
  if(!btn)return;
  const on=isBookStarred(b);
  btn.classList.toggle('active',on);
  btn.setAttribute('aria-pressed',on?'true':'false');
  btn.textContent=on?'★ In WantToRead':'☆ WantToRead';
  btn.disabled=!b;
}
function applyStarToDOM(bookId, on){
  document.querySelectorAll(`[data-star-book="${bookId}"]`).forEach(el=>{
    el.classList.toggle('active',on);
    el.setAttribute('aria-pressed',on?'true':'false');
    if(el.classList.contains('detail-star'))el.textContent=on?'★ WantToRead':'☆ Save';
    else el.textContent=on?'★':'☆';
  });
  const local=state.books.find(x=>Number(x.id)===Number(bookId));
  if(local){
    local.want_to_read=on?10:null;
    const badges=new Set(local.status_badges||[]);
    if(on)badges.add('WantToRead');else badges.delete('WantToRead');
    local.status_badges=[...badges];
  }
  if(state.selected&&Number(state.selected.id)===Number(bookId)){
    state.selected.want_to_read=on?10:null;
    const badges=new Set(state.selected.status_badges||[]);
    if(on)badges.add('WantToRead');else badges.delete('WantToRead');
    state.selected.status_badges=[...badges];
    syncDrawerStar(state.selected);
  }
}
async function toggleBookStar(bookId, triggerBtn){
  const book=state.books.find(x=>Number(x.id)===Number(bookId))||(state.selected&&Number(state.selected.id)===Number(bookId)?state.selected:null);
  const prev=book?isBookStarred(book):triggerBtn?.classList.contains('active');
  const next=!prev;
  applyStarToDOM(bookId,next);
  if(triggerBtn)triggerBtn.disabled=true;
  try{
    const res=await api(`/api/books/${bookId}/want_to_read`,{method:'POST',body:JSON.stringify({saved:next})});
    applyStarToDOM(bookId,Boolean(res.want_to_read));
    toast(res.want_to_read?`Added "${res.title}" to WantToRead basket (syncing to Calibre)`:`Removed "${res.title}" from WantToRead basket (syncing to Calibre)`);
    loadFacets();
    if(state.shelf==='want_to_read'&&!res.want_to_read)loadBooks();
  }catch(e){
    applyStarToDOM(bookId,prev);
    toast(e.message,true);
  }finally{
    if(triggerBtn)triggerBtn.disabled=false;
  }
}
let basketBatchPoll=null;
function watchBasketColabBatch(){
  if(basketBatchPoll)return;
  basketBatchPoll=setInterval(async()=>{
    await loadFacets();
    const bb=state.facets?.basket_batch;
    if(bb&&!bb.running){
      clearInterval(basketBatchPoll);basketBatchPoll=null;
      if(bb.error){toast('Colab batch failed: '+bb.error,true);}
      else{
        const r=bb.last_result||{};
        const msg=r.staged?`Staged ${fmt(r.staged)} book${r.staged===1?'':'s'} to Google Drive for Colab Ultra${r.failed?` (${r.failed} failed)`:''}! Open Conversions to view your queue.`:'No eligible unqueued books found in WantToRead for Colab.';
        toast(msg,r.failed>0&&!r.staged);
      }
      loadBooks();
      poll();
    }
  },2500);
}
$('basket-colab-btn')?.addEventListener('click',async()=>{
  const btn=$('basket-colab-btn');btn.disabled=true;btn.textContent='☁ Starting batch…';
  try{
    const payload={
      voice:$('basket-voice')?.value||'auto',
      limit:Number($('basket-limit')?.value||10),
      skip_owned:!!$('basket-skip-owned')?.checked,
      genre:state.genre,tags:state.tags,query:state.query,
    };
    const res=await api('/api/basket/batch-colab',{method:'POST',body:JSON.stringify(payload)});
    if(res.total===0){
      toast('No eligible unqueued books in WantToRead match your current filters.');
      btn.disabled=false;btn.textContent='☁ Send batch to Colab Ultra';
      return;
    }
    toast(`Staging ${fmt(res.total)} WantToRead book${res.total===1?'':'s'} to Google Drive for Colab Ultra…`);
    await loadFacets();
    watchBasketColabBatch();
  }catch(e){toast(e.message,true);btn.disabled=false;btn.textContent='☁ Send batch to Colab Ultra';}
});
$('basket-local-btn')?.addEventListener('click',async()=>{
  const btn=$('basket-local-btn');btn.disabled=true;btn.textContent='▶ Queueing…';
  try{
    const payload={
      voice:$('basket-voice')?.value||'auto',
      limit:Number($('basket-limit')?.value||10),
      skip_owned:!!$('basket-skip-owned')?.checked,
      genre:state.genre,tags:state.tags,query:state.query,
    };
    const res=await api('/api/basket/batch-local',{method:'POST',body:JSON.stringify(payload)});
    if(res.queued>0){
      toast(`Queued ${fmt(res.queued)} book${res.queued===1?'':'s'} on Local RTX GPU (0 CUs)${res.errors?.length?` · ${res.errors.length} skipped`:''}.`);
      setView('queue');
      await poll();
    }else{
      toast(res.errors?.[0]?.error||'No eligible unqueued books in WantToRead match your current filters.',true);
    }
  }catch(e){toast(e.message,true);}
  finally{btn.disabled=false;btn.textContent='▶ Queue batch on Local RTX';}
});
$('drawer-star-btn')?.addEventListener('click',()=>{if(state.selected)toggleBookStar(state.selected.id,$('drawer-star-btn'));});
async function selectBook(id){
  const bookNonce=++state.bookNonce;
  $('advanced-options').open=false;$('drawer-settings').scrollTop=0;state.lastFocus=document.activeElement;state.selected=null;$('convert-button').disabled=true;if($('colab-stage-btn'))$('colab-stage-btn').disabled=true;syncDrawerStar(null);$('drawer-title').textContent='Opening your book…';$('drawer-author').textContent='';$('drawer-description').textContent='';$('drawer-series').textContent='';$('drawer-format').textContent='';$('drawer-cover').innerHTML='';$('unavailable').classList.add('hidden');$('book-drawer').classList.remove('hidden');$('drawer-backdrop').classList.remove('hidden');document.body.style.overflow='hidden';$('close-drawer').focus();invalidatePreview();
  try{const b=await api(`/api/books/${id}`);if(bookNonce!==state.bookNonce)return;state.selected=b;syncDrawerStar(b);$('drawer-title').textContent=b.title;$('drawer-author').textContent=b.author;$('drawer-format').textContent=b.source_format||b.formats.join(' · ');$('drawer-series').textContent=b.series?`${b.series}${b.series_index?' · Book '+b.series_index:''}`:'';if($('drawer-meta')){const dm=[];if(b.display_rating)dm.push(detailRatingHTML(b));if(b.genre_label)dm.push(`<span class="drawer-pill">${escapeHTML(b.genre_label)}</span>`);if(b.pub_year)dm.push(`<span class="drawer-pill">${b.pub_year}</span>`);if(b.estimated_hours)dm.push(`<span class="drawer-pill">${escapeHTML(fmtHours(b.estimated_hours))} listen</span>`);(b.status_badges||[]).forEach(s=>dm.push(`<span class="status-pill ${statusClass(s)}">${escapeHTML(s)}</span>`));$('drawer-meta').innerHTML=dm.join('');}if($('drawer-tags'))$('drawer-tags').innerHTML=renderInlineTags(b.tags,8);$('drawer-description').textContent=b.description||'A new way to enjoy a book from your collection.';$('drawer-cover').innerHTML=coverMarkup(b);$('convert-button').disabled=!b.available;if($('colab-stage-btn'))$('colab-stage-btn').disabled=!b.available;$('dictionary-scope').value='book';$('dictionary-scope').querySelector('[value="series"]').disabled=!b.series;loadDictionary();loadChapters();if(!b.available){$('unavailable').textContent=b.availability_note||'This ebook cannot be converted yet.';$('unavailable').classList.remove('hidden');}}
  catch(e){$('drawer-title').textContent='Could not open this book';$('unavailable').textContent=e.message;$('unavailable').classList.remove('hidden');}
}
function closeDrawer(){state.previewNonce++;state.previewId=null;$('preview-player').pause();$('book-drawer').classList.add('hidden');$('drawer-backdrop').classList.add('hidden');document.body.style.overflow='';state.lastFocus?.focus();}
$('book-grid').addEventListener('click',e=>{const starBtn=e.target.closest('[data-star-book]');if(starBtn){e.stopPropagation();toggleBookStar(Number(starBtn.dataset.starBook),starBtn);return;}const tb=e.target.closest('[data-tag]');if(tb){e.stopPropagation();addTagFilter(tb.dataset.tag);return;}const sb=e.target.closest('[data-series]');if(sb){e.stopPropagation();state.series=sb.dataset.series;state.sort='series';state.page=1;loadBooks();return;}const card=e.target.closest('[data-book]');if(card)selectBook(card.dataset.book);});
$('book-grid').addEventListener('keydown',e=>{if(e.key!=='Enter'&&e.key!==' ')return;const starBtn=e.target.closest('[data-star-book]');if(starBtn){e.preventDefault();e.stopPropagation();toggleBookStar(Number(starBtn.dataset.starBook),starBtn);return;}const sb=e.target.closest('[data-series]');if(sb){e.preventDefault();e.stopPropagation();state.series=sb.dataset.series;state.sort='series';state.page=1;loadBooks();return;}const card=e.target.closest('[data-book]');if(card){e.preventDefault();selectBook(card.dataset.book);}});
$('close-drawer').addEventListener('click',closeDrawer);$('drawer-backdrop').addEventListener('click',closeDrawer);
document.addEventListener('keydown',e=>{if(e.key==='Escape'&&!document.querySelector('dialog[open]'))closeDrawer();if(e.key==='/'&&!['INPUT','TEXTAREA','SELECT'].includes(document.activeElement.tagName)&&$('book-drawer').classList.contains('hidden')){e.preventDefault();setView('library');$('search-input').focus();}if(e.key==='Tab'&&!document.querySelector('dialog[open]')&&!$('book-drawer').classList.contains('hidden')){const controls=[...$('book-drawer').querySelectorAll('button:not(:disabled),select:not(:disabled),input:not(:disabled),textarea,summary,audio[controls]')].filter(x=>x.getClientRects().length&&getComputedStyle(x).visibility!=='hidden');const first=controls[0],last=controls[controls.length-1];if(e.shiftKey&&document.activeElement===first){e.preventDefault();last.focus();}else if(!e.shiftKey&&document.activeElement===last){e.preventDefault();first.focus();}}});
$('voice').addEventListener('change',customSettings);$('pace').addEventListener('input',()=>{$('pace-label').textContent=Number($('pace').value).toFixed(2)+'×';customSettings();});for(const id of ['skip-notes','skip-frontmatter'])$(id).addEventListener('change',()=>{customSettings();loadChapters();});
$('style-options').addEventListener('click',e=>{const button=e.target.closest('[data-style]');if(button){state.profile=null;$('reading-profile').value='';setStyle(button.dataset.style);}});
for(const id of ['paragraph-pauses','paragraph-pause','chapter-pause'])$(id).addEventListener('change',customSettings);
$('chapter-selection').addEventListener('change',invalidatePreview);
$('reading-profile').addEventListener('change',()=>{const profile=state.profiles.find(p=>p.id===$('reading-profile').value);state.profile=profile||null;state.profileBase=profile||null;if(profile){applyOptions(profile.options);$('profile-name').value=profile.name;}invalidatePreview();loadChapters();});
$('save-profile').addEventListener('click',async()=>{const button=$('save-profile');button.disabled=true;try{const options=selectedOptions();delete options.profile_id;delete options.profile_revision;const prior=state.profileBase?.name===$('profile-name').value?state.profileBase:null;state.profile=await api('/api/profiles',{method:'POST',body:JSON.stringify({name:$('profile-name').value,options,...(prior?{id:prior.id,expected_revision:prior.revision}:{})})});state.profileBase=state.profile;await loadProfiles();toast('Reading profile saved. Queued books keep their settings.');}catch(e){toast(e.message,true);}finally{button.disabled=false;}});
$('dictionary-scope').addEventListener('change',loadDictionary);
$('save-pronunciations').addEventListener('click',async()=>{const d=state.dictionary;if(!d||state.selected?.id!==d.book_id)return;const button=$('save-pronunciations');button.disabled=true;try{const entries=$('pronunciations').value.split('\n').map(s=>s.trim()).filter(Boolean).map(line=>{const i=line.indexOf('=');if(i<=0)throw new Error('Use word = spoken form on each line.');return {word:line.slice(0,i).trim(),spoken:line.slice(i+1).trim()};});await api(`/api/books/${d.book_id}/pronunciations`,{method:'POST',body:JSON.stringify({scope:d.scope,expected_revision:d.revision,entries})});await loadDictionary();invalidatePreview();toast('Pronunciations saved for new previews and conversions.');}catch(e){toast(e.message,true);}finally{button.disabled=false;}});

$('preview-button').addEventListener('click',async()=>{if(!state.selected)return;const nonce=++state.previewNonce;const button=$('preview-button');button.disabled=true;button.textContent='Recording preview…';$('preview-status').textContent='Preparing a passage from your book.';$('preview-player').pause();$('preview-player').classList.add('hidden');try{const job=await api('/api/previews',{method:'POST',body:JSON.stringify({...selectedOptions(),...chapterOption(),...contextChoices(),book_id:state.selected.id})});if(nonce!==state.previewNonce)return;state.previewId=job.id;showPreview(job);}catch(e){if(nonce===state.previewNonce){button.disabled=false;button.textContent='▶ Preview this book';$('preview-status').textContent=e.message;toast(e.message,true);}}});
function showPreview(job){if(!state.previewId||job.id!==state.previewId)return;if(job.status==='ready'){const player=$('preview-player');if(!player.src.endsWith(job.preview_url)){player.src=job.preview_url;player.classList.remove('hidden');player.play().catch(()=>{});}$('preview-status').textContent='Your preview is ready. Listen, then adjust anything.';$('preview-button').disabled=false;$('preview-button').textContent='↻ Hear this voice again';}else if(['failed','cancelled'].includes(job.status)){$('preview-status').textContent=job.error||'The preview was interrupted. Try again.';$('preview-button').disabled=false;$('preview-button').textContent='▶ Preview this voice';}else{$('preview-status').textContent=job.status==='queued'?'Your preview is next. A running book pauses between passages.':'Recording your sample locally…';}}
$('convert-button').addEventListener('click',async()=>{if(!state.selected)return;const button=$('convert-button');button.disabled=true;button.textContent='Adding to the recording room…';try{const job=await api('/api/jobs',{method:'POST',body:JSON.stringify({...selectedOptions(),...chapterOption(),...contextChoices(),contextual_pauses:$('contextual-pauses').checked,book_id:state.selected.id})});saveOptions();closeDrawer();setView('queue');toast(job.status==='ready'?'This narration is already in Plex.':'Your book is in the queue (Local RTX GPU · 0 CUs). You can close this page.');await poll();}catch(e){toast(e.message,true);}finally{button.disabled=!state.selected?.available;button.innerHTML='Create audiobook (Local RTX) <span>→</span>';}});
$('colab-stage-btn')?.addEventListener('click',async()=>{if(!state.selected)return;const btn=$('colab-stage-btn');btn.disabled=true;btn.textContent='☁ Staging to Drive…';try{const res=await api('/api/colab/stage',{method:'POST',body:JSON.stringify({...selectedOptions(),book_id:state.selected.id})});saveOptions();const mb=(Number(res.packet_bytes||0)/(1024*1024)).toFixed(1);toast(`Staged "${res.title}" (${res.chapters} ch · ${mb} MB) to Google Drive for Colab Ultra!`);}catch(e){toast(e.message,true);}finally{btn.disabled=!state.selected?.available;btn.textContent='☁ Send to Colab Ultra';}});

function contextChoices(){const supported=state.config?.voices.find(v=>v.id===$('voice').value)?.lang==='en-us';return {use_reviewed_pronunciations:supported&&!!$('use-context-pronunciations')?.checked};}
function qualityAction(j){if(!j.can_check_quality)return '';const q=j.quality;let label='Quality checks';if(q?.state==='complete')label=q.flags?`${q.flags} to hear · ${q.checked}/${q.total} checked`:`${q.checked}/${q.total} checked`;else if(q?.state==='queued'||q?.state==='running')label='Checks in progress';else if(q?.state==='failed')label='Checks unavailable';return `<button class="text-button quality-link ${q?.flags?'quality-flag':''}" data-quality-job="${j.id}">${escapeHTML(label)}</button>`;}
const STATUS={review:'Ready for review',queued:'Waiting',running:'Narrating',delivering:'Delivering',awaiting_plex:'Indexing in Plex',ready:'Ready in Plex',failed:'Needs attention',cancelled:'Cancelled'};
const COLAB_STATUS={queued:'Staged on Drive',running:'Synthesizing on Colab',awaiting_plex:'Indexing in Plex',ready:'Ready in Plex',failed:'Needs attention'};
function renderColabRunner(){
  const r=state.colabRunner;
  const st=$('colab-runner-status'),lbtn=$('colab-launch-btn'),sbtn=$('colab-stop-btn'),gsel=$('colab-gpu-select'),wsel=$('colab-workers-select');
  if(!r||!st||!lbtn||!sbtn)return;
  const qCnt=(state.colabJobs||[]).filter(x=>x.status==='queued').length;
  if(r.running){
    st.classList.remove('hidden','warn');
    const act=Number(r.active_workers||r.requested_workers||1);
    st.textContent=`⚡ ${act} Colab GPU${act===1?'':'s'} active (${r.completed||0} delivered${r.failed?` · ${r.failed} failed`:''}): ${r.last_message||r.phase}`;
    lbtn.classList.add('hidden');
    sbtn.classList.remove('hidden');
    sbtn.disabled=Boolean(r.stop_requested);
    sbtn.textContent=r.stop_requested?'Stopping after active books…':'■ Stop & release GPUs';
    if(gsel)gsel.disabled=true;
    if(wsel)wsel.disabled=true;
  }else{
    sbtn.classList.add('hidden');
    lbtn.classList.remove('hidden');
    if(gsel)gsel.disabled=false;
    if(wsel)wsel.disabled=false;
    if(!r.authenticated){
      st.classList.remove('hidden');st.classList.add('warn');
      st.textContent='One-time Google sign-in required for automated Colab CLI (`colab usage` on host).';
      lbtn.disabled=true;lbtn.textContent='Sign-in needed on host';
    }else{
      lbtn.disabled=qCnt===0;
      lbtn.textContent=`▶ Launch Colab Ultra (${qCnt} queued)`;
      const msg=r.error?`Last run error: ${r.error}`:(r.last_message||r.usage||'');
      if(msg){st.classList.remove('hidden');st.classList.toggle('warn',Boolean(r.error));st.textContent=msg;}
      else{st.classList.add('hidden');}
    }
  }
}
$('colab-launch-btn')?.addEventListener('click',async()=>{
  const btn=$('colab-launch-btn');btn.disabled=true;btn.textContent='Provisioning Colab GPUs…';
  try{
    const gpu=$('colab-gpu-select')?.value||'A100';
    const workers=Number($('colab-workers-select')?.value||3);
    const res=await api('/api/colab/runner/start',{method:'POST',body:JSON.stringify({gpu,workers,max_books:0,max_hours:12.0})});
    state.colabRunner=res;
    renderColabRunner();
    toast(`Launching ${workers} parallel Colab Ultra ${gpu} worker${workers===1?'':'s'}! Books will auto-deliver to Plex & ABS and GPUs will auto-stop when finished.`);
    await poll();
  }catch(e){toast(e.message,true);btn.disabled=false;renderColabRunner();}
});
$('colab-stop-btn')?.addEventListener('click',async()=>{
  const btn=$('colab-stop-btn');btn.disabled=true;
  try{
    const res=await api('/api/colab/runner/stop',{method:'POST',body:JSON.stringify({force:false})});
    state.colabRunner=res;
    renderColabRunner();
    toast('Colab workers will stop after their active books and release all GPUs.');
  }catch(e){toast(e.message,true);btn.disabled=false;}
});
function renderColabJobs(){
  const sec=$('colab-queue-section'),list=$('colab-queue-list');
  if(!sec||!list)return;
  const items=state.colabJobs||[];
  const runnerActive=Boolean(state.colabRunner?.running);
  sec.classList.toggle('hidden',items.length===0&&!runnerActive);
  renderColabRunner();
  const workersMap=state.colabRunner?.workers||{};
  const sig=JSON.stringify({items,msg:state.colabRunner?.last_message||'',workers:workersMap});
  if(sig===state.colabSignature)return;
  state.colabSignature=sig;
  if(!items.length){list.innerHTML='';return;}
  const qCnt=items.filter(x=>x.status==='queued').length;
  const rCnt=items.filter(x=>x.status==='running').length;
  const sum=$('colab-queue-summary');
  if(sum){
    const parts=[];
    if(qCnt)parts.push(`${fmt(qCnt)} queued`);
    if(rCnt)parts.push(`${fmt(rCnt)} synthesizing`);
    sum.textContent=(parts.length?parts.join(' · ')+' — ':'')+'auto-delivers to Plex & ABS and shuts down all Colab GPUs when finished.';
  }
  const workerByJob=new Map(Object.values(workersMap).filter(w=>w&&w.job_id).map(w=>[w.job_id,w]));
  list.innerHTML=items.map(j=>{
    const voice=state.config.voices.find(v=>v.id===j.voice)?.name||j.voice||'Qwen3 Baritone';
    const book={id:j.book_id,title:j.title,cover:`/api/books/${j.book_id}/cover`};
    const w=workerByJob.get(j.job_id);
    const chDone=Math.max(Number(j.chapters_done||0),Number(w?.chapters_done||0));
    const chTot=Number(j.total_chapters||w?.chapters_total||0);
    const ch=chTot?`${chDone?chDone+'/':''}${chTot} ${chTot===1?'chapter':'chapters'}`:'';
    const rec=j.audio_seconds?` · ${clock(j.audio_seconds)} recorded`:'';
    const pct=chTot>0?Math.min(100,Math.round((chDone/chTot)*100)):0;
    const isRunning=j.status==='running';
    const stCls=j.status==='queued'?'colab-queued':escapeHTML(j.status);
    const badgeTxt=isRunning&&w?.gpu?`☁ ${w.gpu} · ${pct}%`:`☁ ${COLAB_STATUS[j.status]||j.status}`;
    const bar=isRunning?`<progress class="job-progress" max="100" value="${pct}" aria-label="${escapeHTML(j.title)} progress">${pct}%</progress>`:'';
    const subMsg=isRunning&&w?.message?w.message:(isRunning&&state.colabRunner?.current_job_id===j.job_id&&state.colabRunner?.last_message?state.colabRunner.last_message:(j.drive_bundle||'gdrive:BooksmithBatch/queue/'+j.job_id));
    return `<article class="job-card colab-job-card"><div class="job-cover">${coverMarkup(book)}</div><div class="job-main"><div class="job-heading"><div><h3>${escapeHTML(j.title)}</h3><span class="job-author">${escapeHTML(j.author||'')}</span></div><span class="job-status ${stCls}">${escapeHTML(badgeTxt)}</span></div><div class="job-meta">${escapeHTML(voice)} · Qwen3-TTS 1.7B${ch?' · '+escapeHTML(ch):''}${escapeHTML(rec)}</div>${bar}<div class="job-bottom"><span class="job-message">${escapeHTML(subMsg)}</span></div>${j.error?`<p class="job-error">${escapeHTML(j.error)}</p>`:''}</div></article>`;
  }).join('');
}
function renderJobs(){renderColabJobs();const books=state.jobs.filter(j=>j.kind==='book');const hasColab=(state.colabJobs||[]).length>0||Boolean(state.colabRunner?.running);if($('local-queue-heading'))$('local-queue-heading').classList.toggle('hidden',!(books.length>0&&hasColab));$('queue-empty').classList.toggle('hidden',books.length>0||hasColab);const signature=JSON.stringify(books);if(signature===state.queueSignature)return;state.queueSignature=signature;const html=books.map(j=>{const voice=state.config.voices.find(v=>v.id===j.options.voice)?.name||j.options.voice;const style=state.config.styles.find(s=>s.id===j.options.style)?.name||j.options.style;const book={id:j.book_id,title:j.title,cover:`/api/books/${j.book_id}/cover`};let actions='';if(j.status==='ready'&&j.plex_url)actions=(j.can_repair?`<button class="text-button" data-action="repair" data-job="${j.id}">Repair chapter</button>`:'')+`<a class="primary" href="${escapeHTML(j.plex_url)}" target="_blank" rel="noopener noreferrer">Open in Plex ↗</a>`;else if(j.status==='review')actions=`<button class="primary" data-action="approve-repair" data-job="${j.id}">Publish new edition</button><button class="text-button" data-action="cancel" data-job="${j.id}">Discard repair</button>`;else if(['queued','running'].includes(j.status))actions=`<button class="text-button" data-action="cancel" data-job="${j.id}">${j.cancel_requested?'Cancelling…':'Cancel'}</button>`;else if(['failed','cancelled','awaiting_plex'].includes(j.status))actions=`<button class="text-button" data-action="retry" data-job="${j.id}">${j.status==='awaiting_plex'?'Check Plex again':'Resume conversion'}</button>`;actions=qualityAction(j)+actions;const progress=j.status==='ready'||j.status==='awaiting_plex'?100:j.progress;let message=j.message;if(j.status==='running'&&j.total_chunks)message+=` · ${j.done_chunks}/${j.total_chunks} passages${j.eta_seconds?' · about '+clock(j.eta_seconds)+' left':''}`;return `<article class="job-card" data-job-card="${j.id}"><div class="job-cover">${coverMarkup(book)}</div><div class="job-main"><div class="job-heading"><div><h3>${escapeHTML(j.title)}</h3><span class="job-author">${escapeHTML(j.author)}</span></div><span class="job-status ${escapeHTML(j.status)}">${escapeHTML(STATUS[j.status]||j.status)}</span></div><div class="job-meta">${escapeHTML(voice)} · ${escapeHTML(style)} · ${Number(j.options.pace).toFixed(2)}×${j.audio_seconds?' · '+clock(j.audio_seconds)+' recorded':''}${j.total_chapters?' · '+j.total_chapters+' '+(j.total_chapters===1?'chapter':'chapters'):''}</div><progress class="job-progress" max="100" value="${progress}" aria-label="${escapeHTML(j.title)} conversion progress">${progress}%</progress><div class="job-bottom"><span class="job-message">${escapeHTML(message)}</span><div class="job-actions">${actions}</div></div>${j.repair_audio_url?`<p class="field-help">Listen to the repaired chapter before publishing:</p><audio controls preload="none" src="${escapeHTML(j.repair_audio_url)}" class="repair-player"></audio>`:''}${j.error?`<p class="job-error">${escapeHTML(j.error)}</p>`:''}</div></article>`;}).join('');const list=$('queue-list'),template=document.createElement('template');template.innerHTML=html;const prior=new Map([...list.children].map(n=>[n.dataset.jobCard,n]));const keys=new Map(books.map(j=>[j.id,JSON.stringify({...j,quality:null})]));const kept=new Set();[...template.content.children].forEach((fresh,i)=>{const old=prior.get(fresh.dataset.jobCard),key=keys.get(fresh.dataset.jobCard);const node=old?.dataset.renderKey===key?old:fresh;kept.add(node);if(node===old){const a=old.querySelector('[data-quality-job]'),b=fresh.querySelector('[data-quality-job]');if(a&&b){a.textContent=b.textContent;a.className=b.className;}}node.dataset.renderKey=key;if(list.children[i]!==node)list.insertBefore(node,list.children[i]||null);});for(const node of [...list.children])if(!kept.has(node))node.remove();}
$('queue-list').addEventListener('click',async e=>{const button=e.target.closest('[data-action]');if(!button)return;if(button.dataset.action==='repair'){openRepair(button.dataset.job);return;}button.disabled=true;try{await api(`/api/jobs/${button.dataset.job}/${button.dataset.action}`,{method:'POST',body:'{}'});await poll();}catch(error){toast(error.message,true);button.disabled=false;}});
let polling=false;
async function poll(){if(polling||!state.config)return;polling=true;try{const [status,result,colab]=await Promise.all([api('/api/status'),api('/api/jobs'),api('/api/colab/queue').catch(()=>({items:[],queued:0,runner:null}))]);state.jobs=result.items;state.colabJobs=colab.items||[];state.colabRunner=colab.runner||null;const totalQueued=(status.queue||0)+(status.colab_queue||0);$('stat-books').textContent=fmt(status.catalogue.total);$('stat-supported').textContent=fmt(status.catalogue.supported);$('stat-ready').textContent=fmt(status.ready);$('nav-total').textContent=fmt(status.catalogue.total);$('nav-queued').textContent=totalQueued;$('system-state').textContent=status.worker_alive?'Local narrator online':'Narrator offline';$('narrator-state').textContent=totalQueued?`${totalQueued} ${totalQueued===1?'book':'books'} queued (${status.queue||0} local · ${status.colab_queue||0} Colab)`:'Your narrator is ready';if(state.view==='queue')renderJobs();if(state.previewId){const job=state.jobs.find(j=>j.id===state.previewId);if(job)showPreview(job);}}catch{$('system-state').textContent='Reconnecting…';}finally{polling=false;}}

async function init(){try{state.config=await api('/api/config');$('contextual-pauses').checked=!!state.config.capabilities.contextual_pauses;$('contextual-pauses').disabled=!state.config.capabilities.contextual_pauses;$('nav-auditions').classList.toggle('hidden',!state.config.capabilities.auditions);$('voice').innerHTML=state.config.voices.map(v=>`<option value="${escapeHTML(v.id)}">${escapeHTML(v.name)} — ${escapeHTML(v.description)}</option>`).join('');$('voice').value=state.config.default_voice||state.config.voices[0].id;if($('basket-voice')){$('basket-voice').innerHTML='<option value="auto">Auto-cast by genre (Recommended)</option>'+state.config.voices.map(v=>`<option value="${escapeHTML(v.id)}">${escapeHTML(v.name)} — ${escapeHTML(v.description)}</option>`).join('');}$('style-options').innerHTML=state.config.styles.map(s=>`<button class="style-button" data-style="${s.id}">${escapeHTML(s.name)}</button>`).join('');$('delivery-library').textContent=state.config.library;let saved={};try{saved=JSON.parse(localStorage.getItem('booksmith-options')||'{}');}catch{}if(state.config.voices.some(v=>v.id===saved.voice))$('voice').value=saved.voice;if(Number(saved.pace)>=.75&&Number(saved.pace)<=1.25)$('pace').value=saved.pace;$('pace-label').textContent=Number($('pace').value).toFixed(2)+'×';if(typeof saved.skip_notes==='boolean')$('skip-notes').checked=saved.skip_notes;if(typeof saved.skip_frontmatter==='boolean')$('skip-frontmatter').checked=saved.skip_frontmatter;setStyle(state.config.styles.some(s=>s.id===saved.style)?saved.style:'natural',false);applyOptions({...selectedOptions(),...saved,style:state.style});setView(location.hash==='#queue'?'queue':location.hash==='#auditions'&&state.config.capabilities.auditions?'auditions':'library');await Promise.all([loadFacets(),loadBooks(),poll(),loadProfiles()]);if(state.facets?.basket_batch?.running)watchBasketColabBatch();document.dispatchEvent(new Event('booksmith-ready'));setInterval(poll,3000);}catch(error){$('book-grid').innerHTML=`<div class="load-error">${escapeHTML(error.message)} Refresh this page to reconnect.</div>`;}}
init();

let repairParent=null;
async function openRepair(id){try{const info=await api(`/api/jobs/${id}/repair`);repairParent=id;$('repair-title').textContent=info.title;$('repair-chapter').innerHTML=info.chapters.map(c=>`<option value="${c.index}">${escapeHTML(c.title)}</option>`).join('');$('repair-dialog').showModal();}catch(e){toast(e.message,true);}}
$('close-repair').addEventListener('click',()=>$('repair-dialog').close());
$('repair-form').addEventListener('submit',async e=>{e.preventDefault();if(!repairParent)return;const button=$('start-repair');button.disabled=true;try{await api(`/api/jobs/${repairParent}/repair`,{method:'POST',body:JSON.stringify({chapter:Number($('repair-chapter').value)})});$('repair-dialog').close();toast('Preparing a repair. It will wait for your listening approval.');await poll();}catch(error){toast(error.message,true);}finally{button.disabled=false;}});
function auditionCard(x){return `<article class="audition-card"><div><h2>${escapeHTML(x.name||x.id)}</h2><p>${escapeHTML(x.engine)} · ${escapeHTML(x.speaker)}</p><p>${escapeHTML(x.description||x.direction||'')}</p></div><audio controls preload="none" src="/api/auditions/${encodeURIComponent(x.id)}/audio"></audio></article>`;}
async function loadAuditions(){try{const data=await api('/api/auditions');const qwen=data.items.filter(x=>x.kind==='qwen3_active'),kokoro=data.items.filter(x=>x.kind==='kokoro_active'),other=data.items.filter(x=>x.kind!=='qwen3_active'&&x.kind!=='kokoro_active');let html='';if(qwen.length||kokoro.length){$('audition-script').textContent='Dark Fantasy · Seafaring Adventure · History & Non-Fiction — the same three matched passages across every active Booksmith narrator.';if(qwen.length)html+=`<div class="audition-heading" style="margin-top:0"><h2>Qwen3-TTS 1.7B Baritone Narrators (${qwen.length} active · GPU batch)</h2><p>Mature American baritones locked into Booksmith's Colab GPU pipeline ($0 API fees).</p></div>`+qwen.map(auditionCard).join('');if(kokoro.length)html+=`<div class="audition-heading"${qwen.length?'':' style="margin-top:0"'}><h2>Kokoro Local Narrators (${kokoro.length} active · Web UI)</h2><p>Fast local voices available directly in the book conversion drawer.</p></div>`+kokoro.map(auditionCard).join('');if(other.length)html+=`<div class="audition-heading"><h2>Additional samples</h2></div>`+other.map(auditionCard).join('');}else{$('audition-script').textContent=data.items[0]?.text||'Audition samples are being prepared.';html=data.items.map(auditionCard).join('');}$('audition-list').innerHTML=html;}catch(e){$('audition-script').textContent=e.message;}}
document.addEventListener('play',e=>{if(e.target.tagName==='AUDIO')document.querySelectorAll('audio').forEach(a=>{if(a!==e.target)a.pause();});},true);
