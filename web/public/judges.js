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
    pick('#meta').textContent = [provider, model, tokens == null ? '' : tokens + ' tokens',
      'Request ' + response.headers.get('x-request-id')].filter(Boolean).join(' · ');
  } catch (error) {
    pick('#status').textContent = error.message || 'Connection failed. Try again.';
  } finally { button.disabled = false; }
});

// Keep form submission disabled until its JavaScript handler is ready.
pick('button').disabled = false;
