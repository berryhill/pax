const statusEl = document.getElementById('micStatus');
const grantBtn = document.getElementById('grantBtn');
const closeBtn = document.getElementById('closeBtn');

async function requestMicAccess() {
  statusEl.textContent = 'Requesting microphone permission from Chrome...';
  statusEl.classList.remove('mic-status-error', 'mic-status-ok');
  grantBtn.disabled = true;

  try {
    const stream = await navigator.mediaDevices.getUserMedia({
      audio: {
        echoCancellation: true,
        noiseSuppression: true,
        autoGainControl: true,
      },
      video: false,
    });
    for (const track of stream.getTracks()) {
      track.stop();
    }

    statusEl.textContent = 'Microphone enabled! Returning to Pax Side Panel...';
    statusEl.classList.add('mic-status-ok');

    await chrome.runtime.sendMessage({ action: 'micPermissionGranted' }).catch(() => {});
    setTimeout(() => window.close(), 500);
  } catch (err) {
    grantBtn.disabled = false;
    statusEl.classList.add('mic-status-error');
    statusEl.textContent = `Microphone permission was not granted (${err?.name || 'Error'}: ${err?.message || String(err)}). Click "Grant Microphone Access" and allow Chrome's prompt.`;
  }
}

grantBtn.addEventListener('click', () => {
  requestMicAccess();
});

closeBtn.addEventListener('click', () => {
  window.close();
});

// Trigger immediately on open; user can also click the button if Chrome requires a gesture
requestMicAccess();
