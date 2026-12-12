/* Shared provider-specific TTS settings renderer for Settings & My Channels. */
(function () {
  function parseMap(raw) {
    if (!raw) return {};
    if (typeof raw === 'object') return raw;
    try {
      var obj = JSON.parse(raw);
      return (obj && typeof obj === 'object' && !Array.isArray(obj)) ? obj : {};
    } catch (e) {
      return {};
    }
  }

  function providerOf(voiceId, specs) {
    if (!voiceId) return '';
    var i = String(voiceId).indexOf('_');
    if (i <= 0 || i === String(voiceId).length - 1) return '';
    var p = String(voiceId).slice(0, i).toLowerCase();
    return (specs && specs[p]) ? p : '';
  }

  function formatGlobalHint(spec, val) {
    if (val === undefined || val === null || val === '') return '';
    if (spec.type === 'bool') return val ? 'on' : 'off';
    if (spec.type === 'choice') {
      for (var i = 0; i < spec.choices.length; i++) {
        if (spec.choices[i][0] === val) return spec.choices[i][1];
      }
    }
    return String(val);
  }

  function renderFields(container, prov, specs, currentMap, globalMap, isChannel, onChange) {
    container.innerHTML = '';
    var list = (specs && specs[prov]) || [];
    if (!list.length) {
      var msg = document.createElement('span');
      msg.className = 'muted';
      msg.style.fontSize = '12px';
      msg.textContent = 'Select a provider above to configure its settings.';
      container.appendChild(msg);
      return;
    }

    var provData = (currentMap && currentMap[prov]) || {};
    var globData = (globalMap && globalMap[prov]) || {};

    list.forEach(function (spec) {
      var wrap = document.createElement('label');
      wrap.style.cssText = 'display:flex;flex-direction:column;gap:4px;margin:0;min-width:0;';
      if (spec.help) wrap.title = spec.help;

      var lbl = document.createElement('span');
      lbl.style.cssText = 'font-size:12px;color:var(--muted);white-space:nowrap;overflow:hidden;text-overflow:ellipsis;';
      lbl.textContent = spec.label;
      wrap.appendChild(lbl);

      var curVal = provData[spec.key];
      var globVal = globData[spec.key];
      var ctl;

      if (spec.type === 'choice') {
        ctl = document.createElement('select');
        var blank = document.createElement('option');
        blank.value = '';
        if (isChannel) {
          var gh = formatGlobalHint(spec, globVal);
          blank.textContent = gh ? ('inherit (' + gh + ')') : 'inherit (default)';
        } else {
          blank.textContent = '(provider default)';
        }
        ctl.appendChild(blank);
        spec.choices.forEach(function (c) {
          var o = document.createElement('option');
          o.value = c[0];
          o.textContent = c[1];
          if (curVal === c[0]) o.selected = true;
          ctl.appendChild(o);
        });
      } else if (spec.type === 'bool') {
        ctl = document.createElement('select');
        var bBlank = document.createElement('option');
        bBlank.value = '';
        if (isChannel) {
          var bgh = formatGlobalHint(spec, globVal);
          bBlank.textContent = bgh ? ('inherit (' + bgh + ')') : 'inherit (default)';
        } else {
          bBlank.textContent = '(default)';
        }
        ctl.appendChild(bBlank);
        [['1', 'on'], ['0', 'off']].forEach(function (pair) {
          var o = document.createElement('option');
          o.value = pair[0];
          o.textContent = pair[1];
          if ((pair[0] === '1' && curVal === true) || (pair[0] === '0' && curVal === false)) {
            o.selected = true;
          }
          ctl.appendChild(o);
        });
      } else {
        ctl = document.createElement('input');
        ctl.type = 'number';
        if (spec.step !== undefined) ctl.step = String(spec.step);
        if (spec.min !== undefined) ctl.min = String(spec.min);
        if (spec.max !== undefined) ctl.max = String(spec.max);
        if (curVal !== undefined && curVal !== null && curVal !== '') {
          ctl.value = String(curVal);
        }
        if (isChannel) {
          var ngh = formatGlobalHint(spec, globVal);
          ctl.placeholder = ngh ? ('inherit (' + ngh + ')') : ('inherit (' + (spec.placeholder || 'default') + ')');
        } else {
          ctl.placeholder = spec.placeholder || 'default';
        }
      }

      ctl.style.width = '100%';
      ctl.addEventListener('change', function () {
        var raw = ctl.value;
        if (!currentMap[prov]) currentMap[prov] = {};
        if (raw === '' || raw === null) {
          delete currentMap[prov][spec.key];
        } else if (spec.type === 'bool') {
          currentMap[prov][spec.key] = (raw === '1');
        } else if (spec.type === 'int') {
          var iv = parseInt(raw, 10);
          if (!isNaN(iv)) currentMap[prov][spec.key] = iv;
        } else if (spec.type === 'float') {
          var fv = parseFloat(raw);
          if (!isNaN(fv)) currentMap[prov][spec.key] = fv;
        } else {
          currentMap[prov][spec.key] = raw;
        }
        if (Object.keys(currentMap[prov]).length === 0) {
          delete currentMap[prov];
        }
        onChange();
      });

      wrap.appendChild(ctl);
      container.appendChild(wrap);
    });
  }

  window.wrInitTtsGlobal = function (specs, labels) {
    var root = document.querySelector('[data-tts-global]');
    var hidden = document.getElementById('f-tts_settings');
    if (!root || !hidden) return;
    var sel = root.querySelector('.tts-prov-select');
    var fields = root.querySelector('.tts-cfg-fields');
    var map = parseMap(hidden.value);

    function syncHidden() {
      hidden.value = Object.keys(map).length ? JSON.stringify(map) : '';
    }

    function draw() {
      renderFields(fields, sel.value, specs, map, {}, false, syncHidden);
    }

    var initial = 'elevenlabs';
    Object.keys(specs).some(function (p) {
      if (map[p] && Object.keys(map[p]).length) { initial = p; return true; }
      return false;
    });
    if (sel.querySelector('option[value="' + initial + '"]')) sel.value = initial;
    sel.addEventListener('change', draw);
    draw();
  };

  window.wrInitTtsChannels = function (specs, labels, globalRaw, globalVoice) {
    var globalMap = parseMap(globalRaw);
    document.querySelectorAll('[data-tts-channel]').forEach(function (box) {
      var form = box.closest('form');
      var hidden = box.querySelector('input[name="tts_settings"]');
      var provSel = box.querySelector('.tts-prov-select');
      var badge = box.querySelector('.tts-prov-badge');
      var fields = box.querySelector('.tts-cfg-fields');
      var voiceSel = form ? form.querySelector('select[name="default_voice"]') : null;
      if (!hidden || !fields || !provSel) return;

      var map = parseMap(hidden.value);

      var hasChanged = false;

      function syncHidden() {
        hidden.value = Object.keys(map).length ? JSON.stringify(map) : '';
      }

      function voiceProvider() {
        var opt = (voiceSel && voiceSel.selectedIndex >= 0)
          ? voiceSel.options[voiceSel.selectedIndex] : null;
        var v = voiceSel ? voiceSel.value : '';
        if (!v && !hasChanged && voiceSel && voiceSel.dataset.current) {
          v = voiceSel.dataset.current;
        }
        if (v && opt && opt.dataset && opt.dataset.provider) {
          var dp = opt.dataset.provider.toLowerCase();
          if (specs[dp]) return dp;
        }
        if (!v) v = globalVoice || '';
        return providerOf(v, specs);
      }

      function syncProviderFromVoice() {
        var vp = voiceProvider();
        if (vp && provSel.querySelector('option[value="' + vp + '"]')) {
          provSel.value = vp;
        }
        if (badge) {
          badge.textContent = vp ? ('voice: ' + (labels[vp] || vp)) : 'voice: inherit';
        }
      }

      function draw() {
        renderFields(fields, provSel.value, specs, map, globalMap, true, syncHidden);
      }

      syncProviderFromVoice();
      if (!voiceProvider()) {
        var firstSaved = Object.keys(specs).find(function (p) {
          return map[p] && Object.keys(map[p]).length;
        });
        provSel.value = firstSaved || 'elevenlabs';
      }

      provSel.addEventListener('change', draw);
      if (voiceSel) {
        voiceSel.addEventListener('change', function () {
          hasChanged = true;
          syncProviderFromVoice();
          draw();
        });
        voiceSel.addEventListener('tts-voices-loaded', function () {
          syncProviderFromVoice();
          draw();
        });
      }
      draw();
    });
  };
})();
