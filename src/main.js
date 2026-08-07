import './style.css';

const EMPTY_TREE = { id: '', name: '', type: 'folder', open: true, children: [] };

let tree = EMPTY_TREE;
let selectedId = localStorage.getItem('oral-studio-selected') || '';
let recordings = [];
let comparisonAliases = [];
const DEFAULT_COMPARISON_SETTINGS = { single_word_threshold: .78, split_merge_threshold: .93, phonetic_threshold: .65, max_word_span: 3 };
let comparisonSettings = { ...DEFAULT_COMPARISON_SETTINGS };
let comparisonSettingsFeedback = '';
let speechProfile = null;
let selectedRecordingId = null;
let associationLibraryOpen = false;
let recordingsError = '';
const progressStreams = new Map();
let contentError = '';
let parsedDocument = null;
let documentLoadingId = null;
let documentError = '';
let expandedSections = new Set();
let selectedSection = null;
let streams = [];
let audioContext;
let analyser;
let levelFrame;
let mediaRecorder;
let recordingChunks = [];
let comparisonSelection = new Set();

const app = document.querySelector('#app');

function save() {
  localStorage.setItem('oral-studio-selected', selectedId);
}

function escapeHtml(value) {
  return String(value).replace(/[&<>'"]/g, character => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', "'": '&#39;', '"': '&quot;' })[character]);
}

function findNode(id, node = tree, parent = null) {
  if (node.id === id) return { node, parent };
  if (node.children) for (const child of node.children) {
    const result = findNode(id, child, node);
    if (result) return result;
  }
  return null;
}

function selectedNode() { return findNode(selectedId)?.node || tree; }
function selectedRecording() { return recordings.find(recording => recording.id === selectedRecordingId) || null; }
function clearContentSelection() {
  selectedId = tree.id; selectedRecordingId = null; selectedSection = null;
  parsedDocument = null; documentError = ''; documentLoadingId = null; expandedSections = new Set();
  save(); render();
}
function icon(type) { return type === 'folder' ? '[]' : '-'; }
function firstFile(node) { if (node.type === 'file') return node; for (const child of node.children || []) { const file = firstFile(child); if (file) return file; } return null; }

function renderTree(node, depth = 0) {
  const isFolder = node.type === 'folder';
  const protectedRoot = node === tree;
  const selected = node.id === selectedId && !selectedRecordingId && !protectedRoot ? ' selected' : '';
  const children = isFolder && node.open ? `<div class="tree-children">${node.children.map(child => renderTree(child, depth + 1)).join('')}</div>` : '';
  return `<div class="tree-node-wrap">
    <button class="tree-node${selected}${protectedRoot ? ' protected-root' : ''}" ${protectedRoot ? 'aria-disabled="true"' : `data-select="${escapeHtml(node.id)}"`} style="--depth:${depth}">
      <span class="chevron ${isFolder ? '' : 'invisible'}" ${isFolder ? `data-toggle="${escapeHtml(node.id)}"` : ''}>${node.open ? 'v' : '>'}</span>
      <span class="file-icon ${isFolder ? 'folder-icon' : ''}">${icon(node.type)}</span>
      <span class="node-name">${escapeHtml(node.name)}</span>
      ${node.id === selectedId && !selectedRecordingId && !protectedRoot ? '<span class="node-more">...</span>' : ''}
    </button>${children}
  </div>`;
}

function formatDate(value) {
  return new Intl.DateTimeFormat(undefined, { dateStyle: 'medium', timeStyle: 'short' }).format(new Date(value));
}

function formatDuration(value) {
  const seconds = Math.max(0, Math.round(Number(value) || 0));
  const hours = Math.floor(seconds / 3600);
  const minutes = Math.floor((seconds % 3600) / 60);
  const remainder = seconds % 60;
  return hours ? `${hours}:${String(minutes).padStart(2, '0')}:${String(remainder).padStart(2, '0')}` : `${minutes}:${String(remainder).padStart(2, '0')}`;
}

function renderRecordings() {
  if (recordingsError) return `<p class="tree-empty">${escapeHtml(recordingsError)}</p>`;
  const selectedFileId = selectedNode()?.database_id;
  const documentRecordings = recordings.filter(recording => recording.file_id === selectedFileId);
  if (!selectedFileId) return '<p class="tree-empty">Select a document to see its recordings.</p>';
  if (!documentRecordings.length) return '<p class="tree-empty">No recordings for this document.</p>';
  return documentRecordings.map(recording => `<button class="tree-node recording-node${recording.id === selectedRecordingId ? ' selected' : ''}" data-recording="${escapeHtml(recording.id)}" style="--depth:0">
    <span class="file-icon recording-icon">))</span><span class="node-name">${escapeHtml(recording.name)}${recording.document_name ? `<small>${escapeHtml(recording.document_name)}</small>` : ''}</span>
  </button>`).join('');
}

function isDocx(node) { return node?.type === 'file' && node.name.toLowerCase().endsWith('.docx'); }

function renderRun(run) {
  const style = run.style || {}; const rules = [];
  if (style.bold) rules.push('font-weight:700'); if (style.italic) rules.push('font-style:italic'); if (style.underline) rules.push('text-decoration:underline');
  if (style.color) rules.push(`color:${style.color}`); if (style.highlight) rules.push(`background-color:${style.highlight}`);
  if (style.font) rules.push(`font-family:${escapeHtml(style.font)}, sans-serif`); if (style.size_pt) rules.push(`font-size:${style.size_pt}pt`);
  return `<span${rules.length ? ` style="${rules.join(';')}"` : ''}>${escapeHtml(run.text).replace(/\n/g, '<br>')}</span>`;
}

function renderSectionBody(section) {
  return `<div class="section-body">${section.blocks.map(block => {
    const styles = [];
    if (block.align) styles.push(`text-align:${block.align}`);
    if (block.indent_pt) styles.push(`margin-left:${block.indent_pt}pt`);
    if (block.space_after) styles.push(`margin-bottom:${block.space_after}pt`);
    const selected = selectedParagraph?.id === block.paragraph_id;
    return `<div class="paragraph-wrap${selected ? ' selected' : ''}"><p class="doc-paragraph${block.is_list ? ' is-list' : ''}"${styles.length ? ` style="${styles.join(';')}"` : ''}>${block.is_list ? '<span class="list-marker">•</span>' : ''}${block.runs.map(renderRun).join('')}</p><button class="paragraph-action" data-paragraph="${block.paragraph_id}"${selected ? ' aria-pressed="true"' : ''}>${selected ? 'Selected for recording' : 'Record this paragraph'}</button></div>`;
  }).join('')}</div>`;
}

function renderSectionBodyForRecording(section) {
  return `<div class="section-body">${section.blocks.map(block => {
    const styles = [];
    if (block.align) styles.push(`text-align:${block.align}`);
    if (block.indent_pt) styles.push(`margin-left:${block.indent_pt}pt`);
    if (block.space_after) styles.push(`margin-bottom:${block.space_after}pt`);
    return `<p class="doc-paragraph${block.is_list ? ' is-list' : ''}"${styles.length ? ` style="${styles.join(';')}"` : ''}>${block.is_list ? '<span class="list-marker">•</span>' : ''}${block.runs.map(renderRun).join('')}</p>`;
  }).join('')}</div>`;
}

function findSection(sectionId) {
  if (!parsedDocument) return null;
  const section = parsedDocument.sections.find(item => item.database_id === Number(sectionId));
  return section ? { id: section.database_id, title: section.title, text: section.blocks.map(block => block.runs.map(run => run.text).join('')).join(' '), documentName: parsedDocument.name } : null;
}

function findParagraph(paragraphId) {
  if (!parsedDocument) return null;
  for (const section of parsedDocument.sections) {
    const block = section.blocks.find(item => item.paragraph_id === Number(paragraphId));
    if (block) return { id: block.paragraph_id, text: block.runs.map(run => run.text).join(''), sectionTitle: section.title, documentName: parsedDocument.name };
  }
  return null;
}

function renderParsedDocument(document) {
  if (documentLoadingId) return '<div class="document-title"><h2>Loading document...</h2><p>Reading its sections and formatting.</p></div>';
  if (documentError) return `<div class="document-title"><h2>Could not read this document</h2><p>${escapeHtml(documentError)}</p></div>`;
  if (!document) return '';
  if (!document.sections.length) return '<div class="document-title"><h2>No section titles found</h2><p>This DOCX does not contain any 14 pt text-box section headings.</p></div>';
  return `<div class="document-title parsed-document"><h2>${escapeHtml(document.title)}</h2><p>${document.sections.length} sections. Choose a title to reveal its text.</p><div class="section-list">${document.sections.map(section => {
    const open = expandedSections.has(section.id);
    return `<article class="document-section-item${open ? ' open' : ''}"><button class="section-title" data-section="${section.id}" aria-expanded="${open}"><span>${escapeHtml(section.title)}</span><b>${open ? '−' : '+'}</b></button>${open ? renderSectionBody(section) : ''}</article>`;
  }).join('')}</div></div>`;
}

function renderSectionRecordingStatus(recording) {
  if (!recording) return '';
  const progress = Math.max(0, Math.min(Number(recording.transcription_progress) || 0, 100));
  const complete = recording.transcript_status === 'complete';
  const failed = recording.transcript_status === 'failed';
  const score = Number.isFinite(Number(recording.match_score)) ? `${Math.round(Number(recording.match_score))}% match` : 'Ready';
  const status = failed ? 'Failed' : complete ? score : `${progress}%`;
  const stage = failed ? (recording.transcription_error || 'Transcription failed') : complete ? 'Analysis complete' : (recording.transcription_stage || 'Queued');
  return `<button class="section-progress-control${complete ? ' complete' : ''}${failed ? ' failed' : ''}" data-open-recording="${escapeHtml(recording.id)}" aria-label="Open recording status"><span class="section-progress-main"><i><b style="width:${complete || failed ? 100 : progress}%"></b></i><strong>${escapeHtml(status)}</strong></span><small>${escapeHtml(stage)}</small></button>`;
}

function renderRecordingAudioPlayer(recording) {
  const complete = recording.transcript_status === 'complete';
  if (!complete) return `<div class="recording-audio-player pending"><div class="recording-audio-meta"><div><span>SECTION RECORDING</span><strong>${formatDuration(recording.duration_seconds)}</strong></div><small>Transcription is still processing.</small></div><audio controls preload="metadata" src="${escapeHtml(recording.url)}"></audio></div>`;
  const score = Number.isFinite(Number(recording.match_score)) ? `${Math.round(Number(recording.match_score))}% match` : 'Comparison ready';
  return `<div class="recording-audio-player"><div class="recording-audio-meta"><div><span>SECTION RECORDING</span><strong>${formatDuration(recording.duration_seconds)}</strong></div><b>${escapeHtml(score)}</b></div><audio controls preload="metadata" src="${escapeHtml(recording.url)}"></audio></div>`;
}

function sectionRecordingSummary(recording) {
  const duration = formatDuration(recording.duration_seconds);
  const score = Number.isFinite(Number(recording.match_score)) ? `${Math.round(Number(recording.match_score))}% match` : '';
  return score ? `${duration} · ${score}` : duration;
}

function renderParsedDocumentForRecording(document) {
  if (documentLoadingId) return '<div class="document-title"><h2>Loading document...</h2><p>Reading its sections and formatting.</p></div>';
  if (documentError) return `<div class="document-title"><h2>Could not read this document</h2><p>${escapeHtml(documentError)}</p></div>`;
  if (!document) return '';
  if (!document.sections.length) return '<div class="document-title"><h2>No section titles found</h2><p>This DOCX does not contain any 14 pt text-box section headings.</p></div>';
  const documentRecordings = recordings.filter(recording => recording.file_id === document.file_id);
  const totalDuration = documentRecordings.reduce((total, recording) => total + (Number(recording.duration_seconds) || 0), 0);
  const scoredRecordings = documentRecordings.filter(recording => recording.transcript_status === 'complete' && Number.isFinite(Number(recording.match_score)));
  const totalMatch = scoredRecordings.length ? scoredRecordings.reduce((total, recording) => total + Number(recording.match_score), 0) / scoredRecordings.length : null;
  return `<div class="document-title parsed-document"><h2>${escapeHtml(document.title)}</h2><div class="document-recording-summary"><div class="document-recording-total"><span>TOTAL RECORDED TIME</span><strong>${formatDuration(totalDuration)}</strong><small>${documentRecordings.length} ${documentRecordings.length === 1 ? 'section recording' : 'section recordings'}</small></div><div class="document-match-total"><span>TOTAL MATCH</span><strong>${totalMatch === null ? '—' : `${Math.round(totalMatch)}%`}</strong><small>${scoredRecordings.length ? `${scoredRecordings.length} scored ${scoredRecordings.length === 1 ? 'section' : 'sections'}` : 'No completed comparison yet'}</small></div></div><p>${document.sections.length} sections. Choose a title to reveal its text.</p><div class="section-list">${document.sections.map(section => {
    const open = expandedSections.has(section.id);
    const selected = selectedSection?.id === section.database_id;
    const linkedRecording = recordings.find(recording => recording.file_id === document.file_id && recording.section_id === section.database_id);
    return `<article class="document-section-item${open ? ' open' : ''}"><div class="section-header"><div class="section-title-area"><button class="section-toggle-icon" data-section="${section.id}" aria-label="${open ? 'Collapse' : 'Expand'} ${escapeHtml(section.title)}">${open ? '−' : '+'}</button><button class="section-title" data-section="${section.id}" aria-expanded="${open}"><span>${escapeHtml(section.title)}</span>${linkedRecording ? `<em>${escapeHtml(sectionRecordingSummary(linkedRecording))}</em>` : ''}</button></div><div class="section-tools"><div class="section-icon-stack">${linkedRecording ? `<button class="section-recording-link" data-section-recording="${escapeHtml(linkedRecording.id)}" aria-label="Open recording comparison for ${escapeHtml(section.title)}">▶</button>` : ''}</div><div class="section-action-stack"><button class="section-record${selected ? ' selected' : ''}" data-record-section="${section.database_id}">${selected ? 'Selected' : 'Record section'}</button>${renderSectionRecordingStatus(linkedRecording)}</div></div></div>${open ? renderSectionBodyForRecording(section) : ''}</article>`;
  }).join('')}</div></div>`;
}

function renderRecordingTranscriptionProgress(recording) {
  const progress = Math.max(0, Math.min(Number(recording.transcription_progress) || 0, 100));
  const queued = recording.transcript_status === 'queued';
  const stage = recording.transcription_stage || (queued ? 'Queued' : 'Preparing transcription');
  return `<div class="recording-transcription-progress"><div><div class="section-eyebrow">LIVE TRANSCRIPTION</div><h3>${queued ? 'Waiting to process this recording' : 'Transcribing your recording'}</h3><p>${escapeHtml(stage)}</p></div><strong>${progress}%</strong><div class="recording-transcription-track"><i style="width:${progress}%"></i></div><small>Progress updates live while you can continue working in the document.</small></div>`;
}

function renderAssociationRows(aliases, editable = false) {
  return aliases.length ? aliases.map(alias => `<li><span><b>${escapeHtml(alias.source_phrase)}</b><i> = </i>${escapeHtml(alias.spoken_phrase)}</span>${editable ? `<span class="association-row-actions"><button data-edit-alias="${alias.id}">Edit</button><button data-delete-alias="${alias.id}">Delete</button></span>` : ''}</li>`).join('') : '<li class="association-empty">No saved equivalence applies to this transcription.</li>';
}

function renderAssociationPanel(recording, originalSelected, spokenSelected) {
  const aliasIds = new Set((recording.match_alignment?.chunks || []).flatMap(chunk => chunk.words || []).flatMap(word => word.alias_ids || (word.alias_id ? [word.alias_id] : [])));
  const appliedAliases = comparisonAliases.filter(alias => aliasIds.has(alias.id));
  return `<aside class="association-panel"><div class="association-heading"><div><div class="section-eyebrow">ASSOCIATIONS USED HERE</div><strong>Equivalent phrases in this comparison</strong></div><button id="save-comparison-alias"${originalSelected && spokenSelected ? '' : ' disabled'}>Add selected</button></div><p>Select matching concepts in both columns to add an equivalence. Manage the full library from the sidebar.</p><ul class="association-list">${renderAssociationRows(appliedAliases)}</ul></aside>`;
}

function renderAssociationLibrary() {
  const percent = value => Math.round(Number(value) * 100);
  return `<section class="document-section"><div class="section-eyebrow">PROJECT SETTINGS</div><div class="document-card association-library-card"><div class="document-toolbar"><div class="doc-type"><span class="doc-icon">=</span>MATCH SETTINGS</div></div><div class="document-title"><h2>Comparison settings</h2><p>These controls only affect <strong>pink probable matches</strong>, which receive credit. Exact matches remain green regardless of these values; red and yellow words remain unmatched.</p><details class="settings-guide" open><summary>How the matching controls work</summary><p>Each percentage is the minimum confidence required before the program treats a near-match as probably the same thing. Lower values are more forgiving and can improve speech-recognition mistakes, but they also increase the chance of crediting genuinely different words.</p><p>These controls do not recognise paraphrases with different meaning or word order. For those, add a phrase association after reviewing the comparison. Spoken number phrases and digits are normalised separately, so they are not controlled here.</p></details><div class="match-settings"><label>Single-word tolerance <output id="single-word-value">${percent(comparisonSettings.single_word_threshold)}%</output><input id="single-word-threshold" type="range" min="60" max="95" value="${percent(comparisonSettings.single_word_threshold)}"><small><strong>Default: 78%.</strong> Used for one source word against one spoken word after case, accents and punctuation have been normalised. Lower this slightly if recogniser substitutions such as similar endings are repeatedly rejected; raise it if unrelated words are turning pink.</small></label><label>Split / merged wording <output id="split-merge-value">${percent(comparisonSettings.split_merge_threshold)}%</output><input id="split-merge-threshold" type="range" min="75" max="99" value="${percent(comparisonSettings.split_merge_threshold)}"><small><strong>Default: 93%.</strong> Used only when one side is one word and the other is a short word span, for example <em>pluriactividad</em> versus <em>pluria actividad</em>. This stays deliberately strict so an added article or a separate omitted word is not accidentally forgiven.</small></label><label>Phonetic tolerance <output id="phonetic-value">${percent(comparisonSettings.phonetic_threshold)}%</output><input id="phonetic-threshold" type="range" min="55" max="90" value="${percent(comparisonSettings.phonetic_threshold)}"><small><strong>Default: 65%.</strong> A secondary check for Spanish words of at least five letters whose consonant sound pattern is similar. Lower values allow more sound-alike recognition mistakes; higher values require closer spelling and sound evidence.</small></label><label>Maximum phrase span <select id="max-word-span"><option value="1"${comparisonSettings.max_word_span === 1 ? ' selected' : ''}>One word</option><option value="2"${comparisonSettings.max_word_span === 2 ? ' selected' : ''}>Up to two words</option><option value="3"${comparisonSettings.max_word_span === 3 ? ' selected' : ''}>Up to three words</option></select><small><strong>Default: up to three words.</strong> Sets the largest token group considered for a split or merged-word check. It does not match entire paraphrased phrases; larger spans make matching slower and less conservative.</small></label><div class="settings-actions"><button id="save-comparison-settings" class="settings-save">Save matching settings</button><button id="restore-comparison-defaults" class="secondary-button">Restore recommended defaults</button></div><p class="settings-note">Saving recalculates completed comparisons using the selected values. Restoring fills in the recommended values; save them to apply them project-wide.</p></div><div class="settings-divider"></div><h2>Phrase associations</h2><p>Project-wide equivalents you have explicitly confirmed.</p><div class="association-library-list"><ul class="association-list">${comparisonAliases.length ? renderAssociationRows(comparisonAliases, true) : '<li class="association-empty">No saved associations yet. Select phrases in a recording comparison to add one.</li>'}</ul></div></div></div></section>`;
}

function renderSpeechProfile() {
  const guide = document.querySelector('.settings-guide');
  if (!guide) return;
  if (!speechProfile) {
    guide.insertAdjacentHTML('beforebegin', '<section class="speech-profile unavailable"><div class="section-eyebrow">SPEECH RECOGNITION</div><strong>Model information unavailable</strong><p>Start the local backend to see the active transcription model.</p></section>');
    return;
  }
  const vram = speechProfile.gpu_detected ? `${(Number(speechProfile.vram_mb) / 1024).toFixed(1)} GB VRAM detected` : 'No compatible NVIDIA GPU detected';
  const driverHelp = speechProfile.gpu_detected
    ? '<p class="speech-profile-note">The model was chosen automatically from available VRAM. Restart the backend after a hardware or driver change to check again.</p>'
    : `<p class="speech-profile-note">GPU transcription needs an NVIDIA driver. <a href="${escapeHtml(speechProfile.driver_download_url)}" target="_blank" rel="noreferrer">Download or update the NVIDIA driver</a>, then restart the backend. Until then, transcription uses the CPU.</p>`;
  guide.insertAdjacentHTML('beforebegin', `<section class="speech-profile${speechProfile.gpu_detected ? '' : ' cpu'}"><div class="section-eyebrow">SPEECH RECOGNITION</div><div class="speech-profile-heading"><div><strong>${escapeHtml(speechProfile.model)}</strong><span>${escapeHtml(speechProfile.selection)}</span></div><b>${escapeHtml(speechProfile.device)}</b></div><dl><div><dt>Model</dt><dd>${escapeHtml(speechProfile.model)}</dd></div><div><dt>Compute</dt><dd>${escapeHtml(speechProfile.compute_type)}</dd></div><div><dt>Hardware</dt><dd>${escapeHtml(vram)}</dd></div></dl>${driverHelp}</section>`);
}

function renderTranscript(recording) {
  if (recording.transcript_status === 'queued' || recording.transcript_status === 'processing') return renderRecordingTranscriptionProgress(recording);
  if (recording.transcript_status === 'failed') return `<div class="transcript-state error">Transcription failed: ${escapeHtml(recording.transcription_error || 'Unknown error')}</div>`;
  if (recording.transcript_text) {
    const score = Number.isFinite(Number(recording.match_score)) ? `${Math.round(Number(recording.match_score))}% match` : 'Match pending';
    const stored = recording.match_alignment;
    const chunks = stored?.version >= 2 && Array.isArray(stored.chunks) ? stored.chunks : [];
    if (!chunks.length) return `<div class="transcript"><div class="transcript-heading"><div class="section-eyebrow">SPOKEN TEXT</div><strong class="match-score">${score}</strong></div><p>${escapeHtml(recording.transcript_text)}</p></div>`;
    const renderWords = (words, type, chunkIndex) => words.map((word, wordIndex) => {
      const selectionKey = `${type}:${chunkIndex}:${wordIndex}`;
      const text = type === 'original' ? word.source_text : word.spoken_text;
      const hint = word.kind === 'probable' ? `Probable match: ${word.reason || 'similar wording'}${word.confidence ? ` (${word.confidence}% confidence)` : ''}` : 'Click to select for an equivalence';
      return `<button class="comparison-word ${type} ${word.kind}${comparisonSelection.has(selectionKey) ? ' selected-for-alias' : ''}" data-alias-side="${type}" data-alias-chunk="${chunkIndex}" data-alias-word="${wordIndex}" title="${escapeHtml(hint)}">${escapeHtml(text)}</button>`;
    }).join(' ');
    const comparisons = chunks.map((chunk, chunkIndex) => {
      const originalWords = chunk.words.filter(word => word.kind !== 'extra');
      const spokenWords = chunk.words.filter(word => word.kind !== 'missing');
      const addition = chunk.kind === 'addition';
      const originalContent = originalWords.length ? renderWords(originalWords, 'original', chunkIndex) : '<span class="comparison-empty">No matching document text</span>';
      return `<section class="comparison-chunk${addition ? ' addition' : ''}"><div class="comparison-chunk-heading"><strong>${escapeHtml(chunk.label)}</strong><span>${addition ? 'Extra speech' : `${Math.round(chunk.score)}%`}</span></div><div class="comparison-columns"><section class="comparison-column original"><h3>Original text</h3><p>${originalContent}</p></section><section class="comparison-column spoken"><h3>Spoken text</h3><p>${renderWords(spokenWords, 'spoken', chunkIndex)}</p></section></div></section>`;
    }).join('');
    const originalSelected = [...comparisonSelection].some(key => key.startsWith('original:'));
    const spokenSelected = [...comparisonSelection].some(key => key.startsWith('spoken:'));
    return `<div class="transcript comparison">${renderAssociationPanel(recording, originalSelected, spokenSelected)}<div class="transcript-heading"><div class="section-eyebrow">SECTION COMPARISON</div><strong class="match-score">${score}</strong></div>${comparisons}<small class="match-key"><i class="match"></i>Matched <i class="probable"></i>Probable <i class="missing"></i>Missing <i class="extra"></i>Extra</small></div>`;
  }
  return '<div class="transcript-state">No transcript is available for this older recording.</div>';
}

function renderRecordingProgress(node) {
  if (node === tree || node.type !== 'file') return '';
  const documentRecordings = recordings.filter(recording => recording.file_id === node.database_id);
  const recording = documentRecordings.find(item => ['queued', 'processing'].includes(item.transcript_status)) || documentRecordings[0];
  if (!recording) return '';
  const progress = Math.max(0, Math.min(Number(recording.transcription_progress) || 0, 100));
  const complete = recording.transcript_status === 'complete';
  const failed = recording.transcript_status === 'failed';
  const score = Number.isFinite(Number(recording.match_score)) ? `${Math.round(Number(recording.match_score))}% match` : '';
  const label = failed ? (recording.transcription_error || 'Transcription failed') : complete ? `Analysis complete${score ? ` · ${score}` : ''}` : (recording.transcription_stage || 'Queued');
  return `<button class="recording-progress-card${complete ? ' complete' : ''}${failed ? ' failed' : ''}" data-open-recording="${escapeHtml(recording.id)}" aria-label="Open recording ${escapeHtml(recording.name)}"><div class="recording-progress-heading"><span>${complete ? 'RECORDING READY' : failed ? 'RECORDING ISSUE' : 'PROCESSING RECORDING'}</span><strong>${complete ? score : `${progress}%`}</strong></div><div class="recording-progress-label"><b>${escapeHtml(recording.section_title || recording.name)}</b><small>${escapeHtml(label)}</small></div><div class="recording-progress-track"><i style="width:${complete || failed ? 100 : progress}%"></i></div><em>Click to open recording</em></button>`;
}

function renderPreview(node, recording) {
  if (associationLibraryOpen) return renderAssociationLibrary();
  if (recording) return `<section class="document-section">
    <div class="section-eyebrow">SAVED AUDIO EXCERPT</div>
    <div class="document-card audio-preview">
      <div class="document-toolbar"><div class="doc-type"><span class="doc-icon">))</span>AUDIO RECORDING</div></div>
      <div class="document-title"><h2>${escapeHtml(recording.name)}</h2><p>Saved ${formatDate(recording.created_at)}${recording.document_name ? ` · Linked to ${escapeHtml(recording.document_name)}` : ''}</p>${recording.section_title ? `<p class="recording-paragraph">${escapeHtml(recording.section_title)}</p>` : ''}${renderRecordingAudioPlayer(recording)}${renderTranscript(recording)}</div>
    </div>
  </section>`;
  if (node === tree) return `<section class="document-section">
    <div class="section-eyebrow">CURRENT DOCUMENT</div>
    <div class="document-card"><div class="document-title"><h2>No document selected</h2><p>Select a file from the workspace to view it here.</p></div></div>
  </section>`;
  const title = node.type === 'file' ? node.name.replace(/\.[^/.]+$/, '') : node.name;
  const parsedContent = isDocx(node) ? renderParsedDocumentForRecording(parsedDocument?.id === node.id ? parsedDocument : null) : null;
  return `<section class="document-section">
    <div class="section-eyebrow">CURRENT DOCUMENT</div>
    <div class="document-card">
      <div class="document-toolbar"><div class="doc-type"><span class="doc-icon">-</span>${node.type === 'file' ? 'DOCUMENT' : 'FOLDER'}</div><div class="doc-actions"><button id="rename-button">Rename</button>${node.id !== 'content' ? '<button class="danger" id="delete-button">Delete</button>' : ''}</div></div>
      ${parsedContent ?? `<div class="document-title"><h2>${escapeHtml(title)}</h2><p>${node.type === 'file' ? 'Ready for your content' : 'Select a document inside this folder to begin.'}</p></div>`}
    </div>
  </section>`;
}

function render() {
  const recording = selectedRecording();
  const node = selectedNode();
  const hasContentSelection = node !== tree;
  const canEditContent = !contentError;
  const activeName = associationLibraryOpen ? 'Settings' : (recording?.name || (hasContentSelection ? node.name : 'No document selected'));
  const activeRoot = associationLibraryOpen ? 'Project settings' : (recording ? 'Recordings' : (hasContentSelection ? 'Workspace' : ''));
  const showMicrophone = !associationLibraryOpen && !recording;
  const recordingTarget = selectedSection ? `<div class="recording-target"><span>Recording for</span><strong>${escapeHtml(selectedSection.title)}</strong><p>${escapeHtml(selectedSection.text)}</p></div>` : '<div class="recording-target empty"><span>Select a document section to enable recording.</span></div>';
  app.innerHTML = `<main class="app-shell">
    <aside class="sidebar">
      <div class="brand"><div class="brand-mark">O</div><span>oral<span>studio</span></span></div>
      <div class="workspace-label"><span>WORKSPACE</span><span class="create-actions"><button class="icon-button" id="upload-document" aria-label="Upload document"${canEditContent ? '' : ' disabled'}>U</button><button class="icon-button" id="new-file" aria-label="New file"${canEditContent ? '' : ' disabled'}>-</button><button class="icon-button" id="new-folder" aria-label="New folder"${canEditContent ? '' : ' disabled'}>+</button><input id="document-upload" type="file" hidden multiple accept=".doc,.docx,.pdf,.txt,.md,.rtf,.csv,.json,.ppt,.pptx,.xls,.xlsx"></span></div>
      <nav class="file-tree content-tree" aria-label="Workspace files">${tree.children.length ? tree.children.map(child => renderTree(child)).join('') : `<p class="tree-empty">${escapeHtml(contentError || 'No files available.')}</p>`}</nav>
      <div class="workspace-label recordings-label"><span>AUDIO EXCERPTS</span><button class="icon-button refresh-button" id="refresh-recordings" aria-label="Refresh recordings">R</button></div>
      <nav class="file-tree recordings-tree" aria-label="Saved audio excerpts">${renderRecordings()}</nav>
      <button class="association-library-link${associationLibraryOpen ? ' selected' : ''}" id="open-association-library"><span>=</span> Settings</button>
      <div class="sidebar-bottom"><div class="storage"><span class="storage-dot"></span><span>Local workspace</span></div><button class="reset-button" id="reload-content">Reload Content</button></div>
    </aside>
    <section class="workspace">
      <header class="topbar"><div class="breadcrumb">${activeRoot ? `<span>${activeRoot}</span><i>/</i>` : ''}<strong>${escapeHtml(activeName)}</strong></div><div class="top-actions"><span class="saved"><b></b> Local mode</span><button class="avatar">MC</button></div></header>
      <div class="content-area">
        ${showMicrophone ? `<section class="microphone-card">
          <div class="section-eyebrow">VOICE SETUP</div>
          <div class="mic-heading"><div><h1>Check your microphone</h1><p>Choose an input, test its level, then save the excerpt to this computer.</p></div><span class="setup-status">Not listening</span></div>
          ${recordingTarget}
          <div class="mic-controls">
            <label class="select-label">Microphone<select id="microphone-select"><option>Loading audio inputs...</option></select></label>
            <div class="level-group"><div class="level-label"><span>Input level</span><span id="level-text">Waiting for input</span></div><div class="meter"><i></i><i></i><i></i><i></i><i></i><i></i><i></i><i></i><i></i><i></i><i></i><i></i></div></div>
            <button class="listen-button" id="listen-button"${selectedSection || streams.length ? '' : ' disabled'}><span class="mic-symbol">o</span> Start recording</button>
          </div>
          <p class="permission-note">Stopping the recording saves the excerpt and its selected document paragraph in the local database.</p>
        </section>` : ''}
        ${renderPreview(node, recording)}
      </div>
    </section>
  </main>`;
  bindEvents();
  if (associationLibraryOpen) renderSpeechProfile();
  if (showMicrophone) populateMics();
}

function bindEvents() {
  document.querySelectorAll('[data-select]').forEach(button => button.addEventListener('click', () => {
    selectedId = button.dataset.select; selectedRecordingId = null; associationLibraryOpen = false;
    parsedDocument = null; documentError = ''; expandedSections = new Set(); selectedSection = null;
    save(); render(); loadSelectedDocx();
  }));
  document.querySelectorAll('[data-toggle]').forEach(toggle => toggle.addEventListener('click', event => {
    event.stopPropagation();
    const found = findNode(toggle.dataset.toggle);
    if (found?.node.type === 'folder') { found.node.open = !found.node.open; render(); }
  }));
  document.querySelectorAll('[data-recording]').forEach(button => button.addEventListener('click', () => { selectedRecordingId = button.dataset.recording; associationLibraryOpen = false; comparisonSelection.clear(); render(); }));
  document.querySelectorAll('[data-open-recording]').forEach(button => button.addEventListener('click', () => { selectedRecordingId = button.dataset.openRecording; associationLibraryOpen = false; comparisonSelection.clear(); render(); }));
  document.querySelectorAll('[data-section]').forEach(button => button.addEventListener('click', () => {
    const sectionId = button.dataset.section;
    if (expandedSections.has(sectionId)) expandedSections.delete(sectionId); else expandedSections.add(sectionId);
    render();
  }));
  document.querySelectorAll('[data-record-section]').forEach(button => button.addEventListener('click', () => {
    selectedSection = findSection(button.dataset.recordSection); render();
  }));
  document.querySelectorAll('[data-section-recording]').forEach(button => button.addEventListener('click', event => {
    event.stopPropagation(); selectedRecordingId = button.dataset.sectionRecording; associationLibraryOpen = false; comparisonSelection.clear(); render();
  }));
  document.querySelector('#open-association-library')?.addEventListener('click', () => { associationLibraryOpen = true; selectedRecordingId = null; comparisonSelection.clear(); render(); loadSpeechProfile().then(render); });
  document.querySelector('#new-folder').addEventListener('click', () => createItem('folder'));
  document.querySelector('#new-file').addEventListener('click', () => createItem('file'));
  document.querySelector('#upload-document').addEventListener('click', () => document.querySelector('#document-upload').click());
  document.querySelector('#document-upload').addEventListener('change', event => uploadDocuments([...event.target.files]));
  document.querySelector('#rename-button')?.addEventListener('click', renameSelected);
  document.querySelector('#delete-button')?.addEventListener('click', deleteSelected);
  document.querySelector('#reload-content').addEventListener('click', async () => { await loadContentTree(); selectedRecordingId = null; render(); });
  document.querySelector('#listen-button')?.addEventListener('click', toggleListening);
  document.querySelector('#refresh-recordings').addEventListener('click', async () => { await loadRecordings(); render(); });
  document.querySelector('.content-tree')?.addEventListener('click', event => {
    if (event.target.closest('.tree-node')) return;
    clearContentSelection();
  });
  document.querySelectorAll('[data-alias-side]').forEach(button => button.addEventListener('click', () => {
    const key = `${button.dataset.aliasSide}:${button.dataset.aliasChunk}:${button.dataset.aliasWord}`;
    if (comparisonSelection.has(key)) comparisonSelection.delete(key); else comparisonSelection.add(key);
    render();
  }));
  document.querySelector('#save-comparison-alias')?.addEventListener('click', saveComparisonAlias);
  document.querySelectorAll('[data-edit-alias]').forEach(button => button.addEventListener('click', () => editComparisonAlias(Number(button.dataset.editAlias))));
  document.querySelectorAll('[data-delete-alias]').forEach(button => button.addEventListener('click', () => deleteComparisonAlias(Number(button.dataset.deleteAlias))));
  [['single-word-threshold', 'single-word-value'], ['split-merge-threshold', 'split-merge-value'], ['phonetic-threshold', 'phonetic-value']].forEach(([inputId, outputId]) => document.querySelector(`#${inputId}`)?.addEventListener('input', event => { document.querySelector(`#${outputId}`).textContent = `${event.target.value}%`; }));
  document.querySelector('#save-comparison-settings')?.addEventListener('click', saveComparisonSettings);
  document.querySelector('#restore-comparison-defaults')?.addEventListener('click', restoreComparisonDefaults);
}

async function saveComparisonSettings() {
  const payload = { single_word_threshold: Number(document.querySelector('#single-word-threshold').value) / 100, split_merge_threshold: Number(document.querySelector('#split-merge-threshold').value) / 100, phonetic_threshold: Number(document.querySelector('#phonetic-threshold').value) / 100, max_word_span: Number(document.querySelector('#max-word-span').value) };
  const saveButton = document.querySelector('#save-comparison-settings');
  saveButton.disabled = true;
  saveButton.textContent = 'Saving…';
  try { const response = await fetch('/api/comparison-settings', { method: 'PUT', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(payload) }); if (!response.ok) throw new Error((await response.json()).detail || 'Could not save matching settings.'); comparisonSettings = await response.json(); comparisonSettingsFeedback = 'Saved. Completed comparisons have been refreshed with these settings.'; await loadRecordings(); render(); showComparisonSettingsFeedback(); } catch (error) { saveButton.disabled = false; saveButton.textContent = 'Save matching settings'; alert(error.message); }
}

function restoreComparisonDefaults() {
  document.querySelector('#single-word-threshold').value = Math.round(DEFAULT_COMPARISON_SETTINGS.single_word_threshold * 100);
  document.querySelector('#split-merge-threshold').value = Math.round(DEFAULT_COMPARISON_SETTINGS.split_merge_threshold * 100);
  document.querySelector('#phonetic-threshold').value = Math.round(DEFAULT_COMPARISON_SETTINGS.phonetic_threshold * 100);
  document.querySelector('#max-word-span').value = DEFAULT_COMPARISON_SETTINGS.max_word_span;
  document.querySelector('#single-word-value').textContent = '78%';
  document.querySelector('#split-merge-value').textContent = '93%';
  document.querySelector('#phonetic-value').textContent = '65%';
  comparisonSettingsFeedback = 'Recommended defaults restored in the form. Select Save matching settings to apply them.';
  showComparisonSettingsFeedback();
}

function showComparisonSettingsFeedback() {
  const note = document.querySelector('.settings-note');
  document.querySelector('.settings-feedback')?.remove();
  if (note && comparisonSettingsFeedback) note.insertAdjacentHTML('beforebegin', `<p class="settings-feedback">${escapeHtml(comparisonSettingsFeedback)}</p>`);
}

async function saveComparisonAlias() {
  const phraseFor = side => [...document.querySelectorAll(`[data-alias-side="${side}"].selected-for-alias`)].map(word => word.textContent).join(' ');
  const sourcePhrase = phraseFor('original'); const spokenPhrase = phraseFor('spoken');
  if (!sourcePhrase || !spokenPhrase || !selectedRecordingId) return;
  try {
    const aliasResponse = await fetch('/api/comparison-aliases', { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ source_phrase: sourcePhrase, spoken_phrase: spokenPhrase }) });
    if (!aliasResponse.ok) throw new Error((await aliasResponse.json()).detail || 'Could not save the equivalence.');
    const analysisResponse = await fetch(`/api/recordings/${encodeURIComponent(selectedRecordingId)}/reanalyze`, { method: 'POST' });
    if (!analysisResponse.ok) throw new Error((await analysisResponse.json()).detail || 'The equivalence was saved, but this recording could not be refreshed.');
    comparisonSelection.clear(); await Promise.all([loadComparisonAliases(), loadRecordings()]); render();
  } catch (error) { alert(error.message); }
}

async function refreshSelectedRecordingAnalysis() {
  if (!selectedRecordingId) return;
  const response = await fetch(`/api/recordings/${encodeURIComponent(selectedRecordingId)}/reanalyze`, { method: 'POST' });
  if (!response.ok) throw new Error((await response.json()).detail || 'The recording could not be refreshed.');
}

async function editComparisonAlias(aliasId) {
  const alias = comparisonAliases.find(item => item.id === aliasId);
  if (!alias) return;
  const sourcePhrase = prompt('Original document phrase:', alias.source_phrase);
  if (sourcePhrase === null) return;
  const spokenPhrase = prompt('Spoken phrase:', alias.spoken_phrase);
  if (spokenPhrase === null) return;
  try {
    const response = await fetch(`/api/comparison-aliases/${aliasId}`, { method: 'PATCH', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ source_phrase: sourcePhrase, spoken_phrase: spokenPhrase }) });
    if (!response.ok) throw new Error((await response.json()).detail || 'Could not update the equivalence.');
    comparisonSelection.clear(); await refreshSelectedRecordingAnalysis(); await Promise.all([loadComparisonAliases(), loadRecordings()]); render();
  } catch (error) { alert(error.message); }
}

async function deleteComparisonAlias(aliasId) {
  const alias = comparisonAliases.find(item => item.id === aliasId);
  if (!alias || !confirm(`Delete the equivalence “${alias.source_phrase} = ${alias.spoken_phrase}”?`)) return;
  try {
    const response = await fetch(`/api/comparison-aliases/${aliasId}`, { method: 'DELETE' });
    if (!response.ok) throw new Error((await response.json()).detail || 'Could not delete the equivalence.');
    comparisonSelection.clear(); await refreshSelectedRecordingAnalysis(); await Promise.all([loadComparisonAliases(), loadRecordings()]); render();
  } catch (error) { alert(error.message); }
}

function targetFolder() {
  const found = findNode(selectedId);
  if (!found || found.node === tree) return tree;
  return found.node.type === 'folder' ? found.node : (found.parent || tree);
}
async function createItem(type) {
  const name = prompt(`New ${type} name:`);
  if (!name?.trim()) return;
  const folder = targetFolder();
  try {
    const response = await fetch('/api/content/items', { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ parent_id: folder.id, name: name.trim(), type }) });
    if (!response.ok) throw new Error((await response.json()).detail || 'Could not create item.');
    const item = await response.json(); await loadContentTree(); selectedId = item.id; selectedRecordingId = null; save(); render();
  } catch (error) { alert(error.message); }
}
async function uploadDocuments(files) {
  if (!files.length) return;
  const folder = targetFolder();
  try {
    let lastUploaded;
    for (const file of files) {
      const form = new FormData(); form.append('parent_id', folder.id); form.append('file', file, file.name);
      const response = await fetch('/api/content/files', { method: 'POST', body: form });
      if (!response.ok) throw new Error((await response.json()).detail || `Could not upload ${file.name}.`);
      lastUploaded = await response.json();
    }
    await loadContentTree(); selectedId = lastUploaded.id; selectedRecordingId = null; save(); render();
  } catch (error) { alert(error.message); }
}
async function renameSelected() {
  const found = findNode(selectedId); const name = prompt('Rename item:', found.node.name); if (!name?.trim()) return;
  try {
    const response = await fetch('/api/content/items', { method: 'PATCH', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ item_id: selectedId, new_name: name.trim() }) });
    if (!response.ok) throw new Error((await response.json()).detail || 'Could not rename item.');
    const item = await response.json(); await loadContentTree(); selectedId = item.id; save(); render();
  } catch (error) { alert(error.message); }
}
async function deleteSelected() {
  const found = findNode(selectedId); if (!confirm(`Delete "${found.node.name}"?`)) return;
  try {
    const response = await fetch('/api/content/items', { method: 'DELETE', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ item_id: selectedId }) });
    if (!response.ok) throw new Error((await response.json()).detail || 'Could not delete item.');
    const parentId = found.parent.id; await loadContentTree(); selectedId = parentId; save(); render();
  } catch (error) { alert(error.message); }
}

async function loadContentTree() {
  try {
    const response = await fetch('/api/content/tree');
    if (!response.ok) throw new Error('The local API did not respond.');
    const nextTree = await response.json();
    const openStates = new Map();
    function rememberOpen(node) { openStates.set(node.id, node.open); node.children?.forEach(rememberOpen); }
    function restoreOpen(node) { if (openStates.has(node.id)) node.open = openStates.get(node.id); node.children?.forEach(restoreOpen); }
    rememberOpen(tree); restoreOpen(nextTree); tree = nextTree; contentError = '';
    if (!findNode(selectedId) || selectedId === 'content') selectedId = firstFile(tree)?.id || tree.id;
  } catch { contentError = 'Start the local backend to edit Content.'; }
}

async function loadSelectedDocx() {
  const node = selectedNode();
  if (!isDocx(node)) { documentLoadingId = null; return; }
  const itemId = node.id;
  documentLoadingId = itemId; documentError = ''; render();
  try {
    const response = await fetch(`/api/content/document?item_id=${encodeURIComponent(itemId)}`);
    if (!response.ok) throw new Error((await response.json()).detail || 'The document could not be parsed.');
    const document = await response.json();
    if (selectedId === itemId) { parsedDocument = document; documentLoadingId = null; render(); }
  } catch (error) {
    if (selectedId === itemId) { parsedDocument = null; documentLoadingId = null; documentError = error.message; render(); }
  }
}

async function loadRecordings() {
  try {
    const response = await fetch('/api/recordings');
    if (!response.ok) throw new Error('The local API did not respond.');
    recordings = await response.json(); recordingsError = '';
    connectPendingProgressStreams();
  } catch {
    recordings = []; recordingsError = 'Start the local backend to browse recordings.';
  }
}

async function loadComparisonAliases() {
  try {
    const response = await fetch('/api/comparison-aliases');
    if (!response.ok) throw new Error('Could not load the association dictionary.');
    comparisonAliases = await response.json();
  } catch {
    comparisonAliases = [];
  }
}

async function loadComparisonSettings() {
  try { const response = await fetch('/api/comparison-settings'); if (response.ok) comparisonSettings = await response.json(); } catch { /* Backend-free mode uses defaults. */ }
}

async function loadSpeechProfile() {
  try {
    const response = await fetch('/api/system/speech-profile');
    speechProfile = response.ok ? await response.json() : null;
  } catch {
    speechProfile = null;
  }
}

function connectPendingProgressStreams() {
  recordings.filter(recording => ['queued', 'processing'].includes(recording.transcript_status)).forEach(recording => connectProgressStream(recording.id));
}

function connectProgressStream(recordingId) {
  if (progressStreams.has(recordingId)) return;
  const stream = new EventSource(`/api/recordings/${encodeURIComponent(recordingId)}/progress`);
  progressStreams.set(recordingId, stream);
  stream.onmessage = async event => {
    const update = JSON.parse(event.data);
    const recording = recordings.find(item => item.id === recordingId);
    if (recording) Object.assign(recording, {
      transcript_status: update.status,
      transcription_progress: update.progress,
      transcription_stage: update.stage,
      transcription_error: update.error,
      match_score: update.score ?? recording.match_score,
    });
    render();
    if (['complete', 'failed'].includes(update.status)) {
      stream.close(); progressStreams.delete(recordingId);
      await loadRecordings(); render();
    }
  };
  stream.onerror = () => {
    stream.close(); progressStreams.delete(recordingId);
  };
}

async function populateMics() {
  const select = document.querySelector('#microphone-select');
  try {
    const devices = await navigator.mediaDevices?.enumerateDevices(); const mics = devices?.filter(device => device.kind === 'audioinput') || [];
    select.innerHTML = mics.length ? mics.map((mic, index) => `<option value="${mic.deviceId}">${escapeHtml(mic.label || `Microphone ${index + 1}`)}</option>`).join('') : '<option>No microphone detected</option>';
  } catch { select.innerHTML = '<option>Microphone unavailable</option>'; }
}

function resetAudioMeter(meter) {
  cancelAnimationFrame(levelFrame); analyser = undefined;
  meter.classList.remove('active'); meter.querySelectorAll('i').forEach(bar => { bar.style.backgroundColor = ''; bar.style.transform = ''; bar.style.animation = ''; });
  document.querySelector('#level-text').textContent = 'Waiting for input';
}

async function toggleListening() {
  const button = document.querySelector('#listen-button'); const status = document.querySelector('.setup-status'); const meter = document.querySelector('.meter');
  if (streams.length) {
    status.textContent = 'Saving excerpt...'; button.disabled = true;
    if (mediaRecorder?.state === 'recording') mediaRecorder.stop();
    streams.forEach(stream => stream.getTracks().forEach(track => track.stop())); streams = [];
    if (audioContext && audioContext.state !== 'closed') await audioContext.close(); audioContext = undefined;
    resetAudioMeter(meter); button.innerHTML = '<span class="mic-symbol">o</span> Start recording'; button.disabled = false;
    return;
  }
  if (!selectedSection) { status.textContent = 'Select a section first'; return; }
  try {
    const deviceId = document.querySelector('#microphone-select').value;
    const stream = await navigator.mediaDevices.getUserMedia({ audio: deviceId ? { deviceId: { exact: deviceId } } : true });
    streams.push(stream); audioContext = new (window.AudioContext || window.webkitAudioContext)(); analyser = audioContext.createAnalyser(); analyser.fftSize = 256; analyser.smoothingTimeConstant = 0.75;
    audioContext.createMediaStreamSource(stream).connect(analyser);
    startRecorder(stream, selectedSection.id);
    button.innerHTML = '<span class="mic-symbol">[]</span> Stop and save'; status.textContent = 'Recording'; meter.classList.add('active'); document.querySelector('#level-text').textContent = 'Receiving audio'; updateInputLevel();
  } catch { status.textContent = 'Permission needed'; document.querySelector('#level-text').textContent = 'Allow microphone access'; }
}

function startRecorder(stream, sectionId) {
  recordingChunks = [];
  const recorder = new MediaRecorder(stream);
  mediaRecorder = recorder;
  recorder.addEventListener('dataavailable', event => { if (event.data.size) recordingChunks.push(event.data); });
  recorder.addEventListener('stop', async () => {
    const blob = new Blob(recordingChunks, { type: recorder.mimeType || 'audio/webm' }); mediaRecorder = undefined;
    if (!blob.size) return;
    try {
      const saved = await saveAudioExcerpt(blob, sectionId); selectedRecordingId = null; await loadRecordings(); connectProgressStream(saved.id); render();
    } catch (error) {
      recordingsError = error.message || 'Could not save the excerpt.'; render();
    }
  });
  recorder.start();
}

async function saveAudioExcerpt(blob, sectionId) {
  const form = new FormData(); form.append('section_id', sectionId); form.append('audio', blob, 'recording.webm');
  const response = await fetch('/api/recordings', { method: 'POST', body: form });
  if (!response.ok) { const error = await response.json().catch(() => ({})); throw new Error(error.detail || 'Could not save the excerpt.'); }
  return response.json();
}

function updateInputLevel() {
  if (!analyser || !streams.length) return;
  const samples = new Uint8Array(analyser.fftSize); analyser.getByteTimeDomainData(samples);
  let sum = 0; for (const sample of samples) { const centered = (sample - 128) / 128; sum += centered * centered; }
  const level = Math.min(1, Math.sqrt(sum / samples.length) * 3.8); const meter = document.querySelector('.meter');
  meter?.querySelectorAll('i').forEach((bar, index) => { const lit = index / 12 < level; bar.style.animation = 'none'; bar.style.backgroundColor = lit ? '#70bc98' : '#dce7e0'; bar.style.transform = lit ? 'scaleY(1.8)' : 'scaleY(1)'; });
  levelFrame = requestAnimationFrame(updateInputLevel);
}

Promise.all([loadContentTree(), loadRecordings(), loadComparisonAliases(), loadComparisonSettings(), loadSpeechProfile()]).finally(() => { render(); loadSelectedDocx(); });
