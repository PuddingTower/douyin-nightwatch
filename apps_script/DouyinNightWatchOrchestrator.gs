const REPO_OWNER = 'PuddingTower';
const REPO_NAME = 'douyin-nightwatch';
const REPORT_EVENT = 'douyin-nightwatch-report';

const REPORT_DOC_PREFIX = 'DouyinNightWatch_Report_';
const SECRET_RE = /(ghp_[A-Za-z0-9]{20,}|github_pat_[A-Za-z0-9_]{20,}|gho_[A-Za-z0-9]{20,}|AIza[0-9A-Za-z\-_]{30,}|sessionid=[A-Za-z0-9%]{16,}|odin_tt=[A-Za-z0-9%]{16,})/;

function setupDouyinNightWatch() {
  bootstrapTokenFromDrive();
  installDouyinNightWatchTrigger();
  Logger.log('[setupDouyinNightWatch] Ready for ' + REPO_OWNER + '/' + REPO_NAME);
}

function bootstrapTokenFromDrive() {
  const props = PropertiesService.getScriptProperties();
  let token = props.getProperty('GITHUB_TOKEN') || '';

  if (!token) {
    let file = null;
    const folders = DriveApp.getFoldersByName('project_TrendTradingBacktest');
    while (folders.hasNext() && !file) {
      const it = folders.next().getFilesByName('github_token_trend_trading_backtest.json');
      if (it.hasNext()) file = it.next();
    }
    if (!file) {
      const it = DriveApp.getFilesByName('github_token_trend_trading_backtest.json');
      if (it.hasNext()) file = it.next();
    }
    if (!file) {
      throw new Error('Could not find github_token_trend_trading_backtest.json in Google Drive.');
    }
    const cred = JSON.parse(file.getBlob().getDataAsString('UTF-8'));
    token = String(cred.token || cred.github_token || cred.pat || '').trim();
  }

  if (!token) {
    throw new Error('GitHub token is empty.');
  }

  const res = UrlFetchApp.fetch(`https://api.github.com/repos/${REPO_OWNER}/${REPO_NAME}`, {
    method: 'get',
    headers: {
      Authorization: 'Bearer ' + token,
      Accept: 'application/vnd.github+json',
      'X-GitHub-Api-Version': '2022-11-28',
      'User-Agent': 'DouyinNightWatchOrchestrator/1.0',
    },
    muteHttpExceptions: true,
  });
  if (res.getResponseCode() !== 200) {
    throw new Error('GitHub token verification failed on ' + REPO_NAME + ': HTTP ' + res.getResponseCode());
  }
  const repo = JSON.parse(res.getContentText());
  if (!repo.permissions || !repo.permissions.push) {
    throw new Error('GitHub token lacks push permission on ' + REPO_OWNER + '/' + REPO_NAME);
  }

  props.setProperty('GITHUB_TOKEN', token);
  Logger.log('[bootstrapToken] Verified push permission on ' + REPO_OWNER + '/' + REPO_NAME);
}

function installDouyinNightWatchTrigger() {
  const triggers = ScriptApp.getProjectTriggers();
  for (const t of triggers) {
    if (t.getHandlerFunction() === 'runDouyinNightWatchTick') {
      ScriptApp.deleteTrigger(t);
    }
  }
  ScriptApp.newTrigger('runDouyinNightWatchTick')
    .timeBased()
    .everyMinutes(5)
    .create();
  Logger.log('[installTrigger] Installed 5-minute trigger for runDouyinNightWatchTick.');
}

function sha256Hex(str) {
  const bytes = Utilities.computeDigest(Utilities.DigestAlgorithm.SHA_256, str, Utilities.Charset.UTF_8);
  return bytes.map((b) => ('0' + ((b + 256) % 256).toString(16)).slice(-2)).join('');
}

function dispatchToGitHub(token, eventType, clientPayload) {
  const url = `https://api.github.com/repos/${REPO_OWNER}/${REPO_NAME}/dispatches`;
  const resp = UrlFetchApp.fetch(url, {
    method: 'post',
    contentType: 'application/json',
    headers: {
      Authorization: 'Bearer ' + token,
      Accept: 'application/vnd.github+json',
      'X-GitHub-Api-Version': '2022-11-28',
      'User-Agent': 'DouyinNightWatchOrchestrator/1.0',
    },
    payload: JSON.stringify({
      event_type: eventType,
      client_payload: clientPayload,
    }),
    muteHttpExceptions: true,
  });
  const code = resp.getResponseCode();
  if (code !== 204) {
    throw new Error('GitHub dispatch (' + eventType + ') failed: HTTP ' + code + ' ' + resp.getContentText().slice(0, 300));
  }
}

function extractJsonValue(rawText) {
  let text = String(rawText || '')
    .replace(/^\uFEFF/, '')
    .replace(/[\u200B-\u200D\uFEFF]/g, '')
    .trim();
  const fenceMatch = text.match(/```(?:json)?\s*([\s\S]*?)```/i);
  if (fenceMatch) {
    text = fenceMatch[1].trim();
  }
  const objStart = text.indexOf('{');
  const arrStart = text.indexOf('[');
  let start = -1;
  let end = -1;
  if (arrStart !== -1 && (objStart === -1 || arrStart < objStart)) {
    start = arrStart;
    end = text.lastIndexOf(']');
  } else if (objStart !== -1) {
    start = objStart;
    end = text.lastIndexOf('}');
  }
  if (start === -1 || end === -1 || end <= start) {
    throw new Error('No JSON object/array found in report Doc.');
  }
  const slice = text.slice(start, end + 1);
  try {
    return JSON.parse(slice);
  } catch (firstErr) {
    const repaired = slice
      .replace(/\\_/g, '_')
      .replace(/\\\[/g, '[')
      .replace(/\\\]/g, ']');
    return JSON.parse(repaired);
  }
}

function compressItemsB64(items) {
  const canonical = JSON.stringify({ items: items });
  const gzBlob = Utilities.gzip(Utilities.newBlob(canonical, 'application/json', 'reports.json'));
  return Utilities.base64Encode(gzBlob.getBytes());
}

function harvestGeminiReportDocs(token, props) {
  let stateMap = {};
  try {
    stateMap = JSON.parse(props.getProperty('DISPATCHED_DOCS_JSON') || '{}');
  } catch (_) {
    stateMap = {};
  }

  const query = `mimeType = 'application/vnd.google-apps.document' and title contains '${REPORT_DOC_PREFIX}' and trashed = false`;
  const it = DriveApp.searchFiles(query);
  const candidates = [];
  while (it.hasNext()) {
    const f = it.next();
    if (f.getName().indexOf(REPORT_DOC_PREFIX) === 0) {
      candidates.push(f);
    }
  }

  if (candidates.length === 0) {
    Logger.log('[harvest] No DouyinNightWatch_Report_* docs found yet.');
    return;
  }

  candidates.sort((a, b) => a.getName().localeCompare(b.getName()));

  const parsedEntries = [];
  for (const f of candidates.slice(0, 50)) {
    const fId = f.getId();
    const fName = f.getName();
    const rawBody = DocumentApp.openById(fId).getBody().getText();
    if (!rawBody || !rawBody.trim()) continue;
    if (SECRET_RE.test(rawBody)) {
      Logger.log('[security] Skipping doc with secret-like pattern: ' + fName);
      continue;
    }

    const hash = sha256Hex(rawBody.trim());
    if (stateMap[fId] === hash) continue;

    try {
      const parsed = extractJsonValue(rawBody);
      const items = Array.isArray(parsed)
        ? parsed
        : (parsed && Array.isArray(parsed.items) ? parsed.items : (parsed && typeof parsed === 'object' ? [parsed] : []));
      if (items.length > 0) {
        parsedEntries.push({ id: fId, hash: hash, name: fName, items: items });
      }
    } catch (e) {
      Logger.log('[harvest] Skipping unparseable doc ' + fName + ': ' + e);
    }
  }

  if (parsedEntries.length === 0) {
    Logger.log('[harvest] All report docs already synced.');
    return;
  }

  const curItems = [];
  const curDocs = [];
  for (const entry of parsedEntries) {
    const trialItems = curItems.concat(entry.items);
    const trialB64 = compressItemsB64(trialItems);
    if (curItems.length > 0 && trialB64.length > 44000) break;
    if (trialB64.length > 56000) {
      Logger.log('[harvest] Skipping oversized single doc ' + entry.name + ' (' + trialB64.length + 'B)');
      continue;
    }
    curItems.push.apply(curItems, entry.items);
    curDocs.push(entry);
  }

  if (curItems.length === 0) return;

  const gzB64 = compressItemsB64(curItems);
  dispatchToGitHub(token, REPORT_EVENT, {
    count: curItems.length,
    reports_gz_b64: gzB64,
  });
  for (const d of curDocs) {
    stateMap[d.id] = d.hash;
    Logger.log('[harvest] Synced ' + d.name);
  }

  const keys = Object.keys(stateMap);
  if (keys.length > 240) {
    const trimmed = {};
    for (const k of keys.slice(keys.length - 240)) trimmed[k] = stateMap[k];
    stateMap = trimmed;
  }
  props.setProperty('DISPATCHED_DOCS_JSON', JSON.stringify(stateMap));
}

function resetHarvestState() {
  PropertiesService.getScriptProperties().deleteProperty('DISPATCHED_DOCS_JSON');
  Logger.log('[resetHarvestState] Cleared DISPATCHED_DOCS_JSON.');
}

function runDouyinNightWatchTick() {
  const lock = LockService.getScriptLock();
  if (!lock.tryLock(5000)) return;
  try {
    const props = PropertiesService.getScriptProperties();
    const token = props.getProperty('GITHUB_TOKEN');
    if (!token) throw new Error('GITHUB_TOKEN missing. Run setupDouyinNightWatch() first.');
    harvestGeminiReportDocs(token, props);
  } finally {
    lock.releaseLock();
  }
}
