(() => {
  const relay = document.querySelector('[data-site-sync-prepare]');
  if (!relay) return;

  let running = false;
  const localHeaders = () => ({
    'Content-Type': 'application/json',
    'X-CSRFToken': window.CSRF_TOKEN,
  });

  async function pull() {
    let page = 0;
    let offset = 0;
    while (true) {
      const request = await fetch(relay.dataset.siteSyncPull, {
        method: 'POST', headers: localHeaders(), credentials: 'same-origin', body: JSON.stringify({ page, offset }),
      });
      if (!request.ok || request.status === 204) return;
      const { message_id, urls, body, headers, local_more } = await request.json();
      let accepted = false;
      for (const url of urls) {
        try {
          const response = await fetch(url, {
            method: 'POST', mode: 'cors', credentials: 'omit', redirect: 'error',
            headers, body, signal: AbortSignal.timeout(15000),
          });
          if (!response.ok) continue;
          const proof = Object.fromEntries(
            ['Sender', 'Recipient', 'Message', 'Time', 'Signature'].map((name) => {
              const header = `X-Sync-${name}`;
              return [header, response.headers.get(header)];
            }),
          );
          const result = await fetch(relay.dataset.siteSyncPullComplete, {
            method: 'POST', headers: localHeaders(), credentials: 'same-origin',
            body: JSON.stringify({ message_id, body: await response.text(), headers: proof }),
          });
          if (result.ok) {
            const { shared_more, next_offset } = await result.json();
            if (Number.isInteger(next_offset) && next_offset > offset) {
              offset = next_offset;
            } else {
              if (!shared_more && !local_more) return;
              page++;
              offset = 0;
            }
            accepted = true;
            break;
          }
        } catch {
          // Try the next route to the same Master.
        }
      }
      if (!accepted) return;
    }
  }

  async function send() {
    if (running || document.hidden) return;
    running = true;
    try {
      const response = await fetch(relay.dataset.siteSyncPrepare, {
        method: 'POST', headers: localHeaders(), credentials: 'same-origin',
      });
      if (!response.ok) return;
      if (response.status === 204) {
        await pull();
        return;
      }
      const { message_id, urls, body, headers } = await response.json();
      const complete = (result) => fetch(relay.dataset.siteSyncComplete, {
        method: 'POST', headers: localHeaders(), credentials: 'same-origin',
        body: JSON.stringify({ message_id, ...result }),
      });
      let contacted = false;
      let authenticationError = false;
      for (const url of urls) {
        try {
          const reply = await fetch(url, {
            method: 'POST', mode: 'cors', credentials: 'omit', redirect: 'error',
            headers, body, signal: AbortSignal.timeout(15000),
          });
          contacted = true;
          authenticationError ||= reply.status === 401 || reply.status === 403;
          if (reply.ok) {
            const receipt = await reply.json();
            if ((await complete({ receipt })).ok) {
              await pull();
              return;
            }
          }
        } catch {
          // A different route may still reach the same Master.
        }
      }
      await complete({
        health: contacted ? 'error' : 'unreachable',
        error: authenticationError ? 'authentication' : contacted ? 'upload' : 'network',
      });
    } catch {
      // The server-side queue retains the batch for the next polling attempt.
    } finally {
      running = false;
    }
  }

  send();
  window.setInterval(send, 60000);
  document.addEventListener('visibilitychange', send);
})();
