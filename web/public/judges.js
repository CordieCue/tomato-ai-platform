const pick = (selector) => document.querySelector(selector);
let key;

async function checked(path, options) {
  const response = await fetch(path, options);
  if (!response.ok) {
    const data = await response.json().catch(() => ({}));
    if (response.status === 401) key = undefined;
    throw new Error(data.error?.message || data.detail || ('Request failed (HTTP ' + response.status + ')'));
  }
  return response;
}

pick('form').addEventListener('submit', async event => {
  event.preventDefault();
  const button = pick('button');
  if (button.disabled) return;
  button.disabled = true;
  pick('#answer').textContent = '';
  pick('#meta').textContent = '';
  pick('#status').textContent = 'Connecting to the gateway…';
  try {
    if (!key) {
      const team = await checked('/api/eval/team', {method:'POST', headers:{'Content-Type':'application/json'}, body:JSON.stringify({rpm:12,budget_inr:5})});
      key = (await team.json()).api_key;
    }
    const headers = {'Authorization':'Bearer ' + key, 'Content-Type':'application/json'};
    if (pick('#chaos').checked) headers['X-Tomato-Chaos'] = 'fail-provider=llama';
    const response = await checked('/v1/chat/completions', {
      method:'POST', headers,
      body:JSON.stringify({model:'auto', messages:[{role:'user',content:pick('#prompt').value}],
        stream:true, stream_options:{include_usage:true}, max_tokens:128, temperature:0.2})
    });
    const provider = response.headers.get('x-tomato-provider');
    const model = response.headers.get('x-tomato-model');
    const fallback = response.headers.get('x-tomato-fallback') === 'true';
    const route = (response.headers.get('x-tomato-attempts') || '').replaceAll('=', ' ').replaceAll('_', ' ').replaceAll(', ', ' → ');
    pick('#status').textContent = 'Streaming from ' + provider + '…';
    const reader = response.body.pipeThrough(new TextDecoderStream()).getReader();
    let buffer = '', complete = false, tokens;
    while (true) {
      const {done,value} = await reader.read();
      if (done) break;
      buffer += value;
      let newline;
      while ((newline = buffer.indexOf('\n')) >= 0) {
        const line = buffer.slice(0,newline).trimEnd();
        buffer = buffer.slice(newline+1);
        if (!line.startsWith('data:')) continue;
        const data = line.slice(5).trim();
        if (data === '[DONE]') { complete = true; continue; }
        const chunk = JSON.parse(data);
        if (chunk.error) throw new Error(chunk.error.message);
        pick('#answer').textContent += chunk.choices?.[0]?.delta?.content || '';
        if (chunk.usage) tokens = chunk.usage.total_tokens;
      }
    }
    if (!complete) throw new Error('The stream stopped before completion.');
    pick('#status').textContent = fallback ? 'Completed using the fallback provider.' : 'Completed.';
    pick('#meta').textContent = [route || provider, model, tokens == null ? '' : tokens + ' tokens',
      'Request ' + response.headers.get('x-request-id')].filter(Boolean).join(' · ');
  } catch (error) {
    pick('#status').textContent = error.message || 'Connection failed. Try again.';
  } finally { button.disabled = false; }
});

// Keep form submission disabled until its JavaScript handler is ready.
pick('button').disabled = false;

async function readReceipt(id, authorization) {
  for (let i = 0; i < 12; i++) {
    const response = await fetch('/api/eval/receipts/' + encodeURIComponent(id), {headers:{Authorization:authorization}});
    if (response.ok) return response.json();
    if (response.status !== 404) throw new Error('Receipt lookup failed (HTTP ' + response.status + ')');
    await new Promise(resolve => setTimeout(resolve, 500));
  }
  throw new Error('Trace has not arrived. Request ' + id);
}

async function trial(authorization, outage, model = 'auto') {
  const headers = {Authorization:authorization, 'Content-Type':'application/json'};
  if (outage) headers['X-Tomato-Chaos'] = 'fail-provider=' + outage;
  const response = await checked('/v1/chat/completions', {
    method:'POST', headers, body:JSON.stringify({model, temperature:0.2, max_tokens:outage?.includes(',') ? 512 : 48,
      messages:[{role:'user',content:'In one sentence, acknowledge a late delivery. Synthetic customer email is test@example.org.'}]})
  });
  const reply = await response.json();
  const receipt = await readReceipt(response.headers.get('x-request-id'), authorization);
  return {outage, reported_tokens:reply.usage?.total_tokens, receipt};
}

pick('#drill').addEventListener('click', async () => {
  const button = pick('#drill'), status = pick('#drill-status'), result = pick('#drill-result'), download = pick('#download');
  button.disabled = true;
  result.hidden = download.hidden = true;
  if (download.href) URL.revokeObjectURL(download.href);
  try {
    status.textContent = 'Running the baseline and waiting for its trace…';
    const team = await checked('/api/eval/team', {method:'POST', headers:{'Content-Type':'application/json'},
      body:JSON.stringify({rpm:4,budget_inr:2})});
    const authorization = 'Bearer ' + (await team.json()).api_key;
    const hosted = pick('#hosted-outage').checked;
    const baseline = await trial(authorization, undefined, hosted ? 'llama' : 'auto');
    const failures = hosted ? ['llama','ollama'] : [baseline.receipt.provider];
    status.textContent = 'Simulating an outage of ' + failures.join(' and ') + '…';
    const alternate = await trial(authorization, failures.join(','), baseline.receipt.model);
    const runs = [baseline, alternate];
    const verified = alternate.receipt.provider !== baseline.receipt.provider && alternate.receipt.fallback &&
      (!hosted || alternate.receipt.provider === 'kilo') &&
      failures.every(name => alternate.receipt.attempts.some(a => a.provider === name && a.status === 'chaos_injected')) &&
      runs.every(r => r.receipt.redactions > 0 && r.receipt.status === 200 && r.reported_tokens > 0 &&
        r.receipt.pending_attempts === 0 && r.receipt.settled_tokens === r.reported_tokens &&
        Math.abs(r.receipt.settled_inr - r.receipt.cost_inr) < 0.000001);
    result.textContent = runs.map((r,i) => (i ? 'Outage' : 'Baseline') + ' · ' +
      r.receipt.attempts.map(a => a.provider + ' (' + a.status + ')').join(' → ') + '\n' +
      r.reported_tokens + ' reported / ' + r.receipt.settled_tokens + ' settled tokens · ₹' +
      r.receipt.settled_inr + ' · ' + r.receipt.redactions + ' redaction(s)').join('\n\n');
    status.textContent = verified ? 'Verified failover, redaction and accounting.' : 'Review the receipts. One or more checks differed.';
    download.href = URL.createObjectURL(new Blob([JSON.stringify({verified,runs},null,2)],{type:'application/json'}));
    result.hidden = download.hidden = false;
  } catch (error) { status.textContent = error.message; }
  finally { button.disabled = false; }
});
pick('#drill').disabled = false;

checked('/api/eval/providers').then(response => response.json()).then(({providers}) => {
  pick('#hosted-option').hidden = !['llama', 'ollama', 'kilo'].every(name => providers.includes(name));
}).catch(() => { /* The ordinary rehearsal still works when discovery is unavailable. */ });
