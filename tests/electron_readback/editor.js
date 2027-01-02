// 只在隔离临时目录运行。编辑器没有联网、聊天或自动回传能力。
// 支持 FIXTURE_SCENARIO:
//   standard (默认) | async_lag | draft | attachment | truncation | dual_page | no_composer | remount_start_caret
//   slow_submit | *_after_return（回车后的异步重绘和接手对照）
const { app, BrowserWindow } = require('electron')
const { createHash } = require('node:crypto')
const { appendFileSync, existsSync, writeFileSync } = require('node:fs')
const { join } = require('node:path')

app.setActivationPolicy('prohibited')
app.commandLine.appendSwitch('force-renderer-accessibility')
app.commandLine.appendSwitch('disable-background-networking')
app.setPath('userData', process.env.HOME)
let win

const SCENARIO = process.env.FIXTURE_SCENARIO || 'standard'
const REMOUNT_RID = process.env.FIXTURE_RID || 'c'.repeat(32)

// 仅使用实际收到的 beforeinput 和 Enter 事件生成段落。编辑器不知道待投正文。
function editor(scenario, remountRid) {
  const box = document.querySelector('[contenteditable]')
  if (!box) return
  function caretEnd() {
    const selection = getSelection()
    if (!box.lastChild) return
    selection.selectAllChildren(box.lastChild)
    selection.collapseToEnd()
  }
  function caretStart() {
    const selection = getSelection()
    if (!box.firstChild) return
    selection.selectAllChildren(box.firstChild)
    selection.collapseToStart()
  }
  if (scenario === 'draft') {
    box.innerHTML = '<p>用户未发送草稿保护样本</p>'
    box.focus()
    caretEnd()
  } else if (scenario === 'attachment') {
    box.innerHTML = '<p><br></p>'
    const img = document.createElement('img')
    img.alt = 'attachment-preview'
    img.setAttribute('aria-label', 'attachment-preview')
    img.width = 48
    img.height = 48
    img.src = 'data:image/gif;base64,R0lGODlhAQABAIAAAAAAAP///ywAAAAAAQABAAACAUwAOw=='
    box.appendChild(img)
    box.focus()
  } else if (scenario === 'remount_start_caret') {
    // 复刻真实原会话 [42,0,16] 失焦残文与重挂后 0,0 起始光标 + AXWebArea 短暂回跳
    box.innerHTML = '<p>[synapse:' + remountRid + ']<br><br>' + '字'.repeat(16) + '</p>'
    box.addEventListener('focus', () => setTimeout(() => { box.blur() }, 50), { once: true })
  } else {
    box.focus()
    caretEnd()
  }

  let pendingQueue = []
  let flushTimer = null
  function flushAsyncQueue() {
    flushTimer = null
    const items = pendingQueue
    pendingQueue = []
    for (const item of items) {
      if (item.kind === 'text') {
        box.lastChild.textContent += item.data
      } else if (item.kind === 'shiftEnter') {
        box.insertAdjacentHTML('beforeend', '<p><br></p>')
      } else if (item.kind === 'enter') {
        console.log('submit=' + [...box.children].map(p => p.textContent).join('\n'))
        box.innerHTML = '<p><br></p>'
      }
      caretEnd()
    }
  }

  box.addEventListener('beforeinput', event => {
    event.preventDefault()
    if (scenario === 'remount_start_caret' && event.inputType === 'deleteContentBackward') {
      const selLen = (getSelection() || '').toString().length
      if (selLen >= 58) {
        box.innerHTML = '<p><br></p>'
        caretStart()
        console.log('retracted=empty')
      }
      return
    }
    if (event.inputType !== 'insertText' || !event.data) return
    if (scenario === 'truncation') {
      // 模拟写中篡改/截断反例：写入中途丢弃当前块并注入外部插话，验证生产驱动严格拦截、零提交、零盲删
      const cur = [...box.children].map(p => p.textContent).join('\n')
      if (cur.length >= 16 && !cur.includes('USER_INTERJECT')) {
        box.lastChild.textContent += 'USER_INTERJECT'
      } else {
        box.lastChild.textContent += event.data
      }
      caretEnd()
      return
    }
    if (scenario === 'async_lag') {
      pendingQueue.push({ kind: 'text', data: event.data })
      if (!flushTimer) flushTimer = setTimeout(flushAsyncQueue, 45)
      return
    }
    box.lastChild.textContent += event.data
    caretEnd()
  })

  // 焦点转移或编辑器重挂后，重复的 Return 可能落在别的元素上，必须在文档层计数。
  document.addEventListener('keydown', event => {
    if (event.key === 'Enter' && !event.shiftKey) console.log('event=return')
  }, true)

  function afterReturn() {
    // 改稿旧例在收件前截获 Return，其余场景均先按原文收件一次。
    if (scenario !== 'changed_after_return') {
      console.log('submit=' + [...box.children].map(p => p.textContent).join('\n'))
    }
    let current = box
    if (scenario === 'changed_after_return' || scenario === 'blur_edit_after_return') {
      box.innerHTML = '<p>USER_INTERJECT</p>'
      console.log('event=edited')
    }
    if (scenario !== 'slow_submit' && scenario !== 'changed_after_return') {
      box.blur()
      if (scenario === 'takeover_after_return') {
        const other = document.createElement('textarea')
        other.value = 'USER_DRAFT'
        document.body.appendChild(other)
        other.focus()
      } else if (scenario === 'session_after_return') {
        document.title = 'Other-Session'
      } else if (scenario === 'remount_after_return') {
        current = box.cloneNode(false)
        current.innerHTML = '<p><br></p>'
        box.replaceWith(current)
        console.log('event=remounted')
      } else if (scenario === 'redraw_after_return') {
        // 只替换段落子树，原编辑器保持挂载，清空前一段时间仍能读到完整原文。
        setTimeout(() => {
          // 多次重绘使跨代回读可以稳定复现。只在 26 次段落替换全部发生后记录事件。
          let remaining = 26
          const refresh = setInterval(() => {
            box.replaceChildren(...[...box.childNodes].map(node => node.cloneNode(true)))
            if (--remaining === 0) {
              clearInterval(refresh)
              console.log('event=redrawn')
            }
          }, 10)
        }, 80)
      }
    }
    setTimeout(() => {
      current.innerHTML = '<p><br></p>'
      if (current.isConnected && !current.textContent) {
        console.log('event=cleared-' + document.activeElement.tagName)
      }
    }, scenario === 'slow_submit' || scenario === 'changed_after_return' ? 1600 : 480)
  }

  box.addEventListener('keydown', event => {
    if (event.key !== 'Enter') return
    event.preventDefault()
    if (scenario === 'async_lag') {
      pendingQueue.push({ kind: event.shiftKey ? 'shiftEnter' : 'enter' })
      if (!flushTimer) flushTimer = setTimeout(flushAsyncQueue, 45)
      return
    }
    if (!event.shiftKey && (scenario === 'slow_submit' || scenario.endsWith('_after_return'))) {
      afterReturn()
      return
    }
    if (event.shiftKey) {
      box.insertAdjacentHTML('beforeend', '<p><br></p>')
    } else {
      console.log('submit=' + [...box.children].map(p => p.textContent).join('\n'))
      box.innerHTML = '<p><br></p>'
    }
    caretEnd()
  })
}

function buildHtml() {
  const title = process.env.FIXTURE_TITLE || 'Synapse-Fixture'
  const csp = '<meta http-equiv="Content-Security-Policy" content="default-src \'none\'; style-src \'unsafe-inline\'; img-src data:">'
  if (SCENARIO === 'no_composer') {
    return '<!doctype html>' + csp + '<title>' + title + '</title>' +
      '<main><p>Read-only view without composer</p></main>'
  }
  let historyBlock = ''
  if (SCENARIO === 'async_lag') {
    // 模拟长会话大历史 DOM 节点（不阻塞可见输入框）
    const rows = []
    for (let i = 0; i < 400; i++) rows.push('<article>msg-' + i + '</article>')
    historyBlock = '<section id="history" style="height:120px;overflow:auto">' + rows.join('') + '</section>'
  }
  let hiddenPane = ''
  if (SCENARIO === 'dual_page') {
    // 模拟双页面 Electron 中折叠/离屏的隐藏旧页 + 正常前景活动页
    const junk = []
    for (let i = 0; i < 300; i++) junk.push('<div>inactive-pane-node-' + i + '</div>')
    hiddenPane = '<div aria-hidden="true" style="position:fixed;left:-9999px;top:0;width:0;height:0;overflow:hidden">' + junk.join('') + '</div>'
  }
  const boxHeight = SCENARIO === 'remount_start_caret' ? '97px' : '560px'
  return '<!doctype html>' + csp + '<title>' + title + '</title>' +
    '<style>.ProseMirror{position:fixed;bottom:0;left:0;width:100%;height:' + boxHeight + ';white-space:pre-wrap;overflow:auto}p{margin:0}</style>' +
    hiddenPane + historyBlock +
    '<div role="textbox" aria-multiline="true" contenteditable="true" spellcheck="false" class="ProseMirror"><p><br></p></div>'
}

app.whenReady().then(async () => {
  app.setAccessibilitySupportEnabled(true)
  win = new BrowserWindow({
    show: false, skipTaskbar: true, width: 890, height: 710, hasShadow: false,
    webPreferences: { backgroundThrottling: false, contextIsolation: true, nodeIntegration: false, sandbox: true }
  })
  win.setIgnoreMouseEvents(true)
  win.setOpacity(0)
  await win.loadURL('data:text/html;charset=utf-8,' + encodeURIComponent(buildHtml()))
  win.webContents.on('console-message', event => {
    if (event.message.startsWith('submit=')) {
      const hash = createHash('sha256').update(event.message.slice(7)).digest('hex')
      appendFileSync(join(process.env.HOME, 'received'), hash + '\n')
    } else if (event.message.startsWith('event=')) {
      appendFileSync(join(process.env.HOME, 'events'), event.message.slice(6) + '\n')
    } else if (event.message === 'retracted=empty') {
      appendFileSync(join(process.env.HOME, 'retracted'), 'empty\n')
    }
  })
  await win.webContents.executeJavaScript('(' + editor.toString() + ')(' + JSON.stringify(SCENARIO) + ',' + JSON.stringify(REMOUNT_RID) + ')')
  win.showInactive()
  app.setActivationPolicy('prohibited')
  if (win.getOpacity() !== 0 || win.isFocused()) return app.exit(2)
  writeFileSync(join(process.env.HOME, 'ready'), '1')
  const stop = setInterval(() => {
    if (existsSync(join(process.env.HOME, 'stop'))) {
      clearInterval(stop)
      app.quit()
    }
  }, 100)
  setTimeout(() => app.quit(), 120000)
}).catch(() => app.exit(2))
