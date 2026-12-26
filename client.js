window.__ModuleLoader__.load({
  id: '@local/dsh-voice-input-ru',
  factory(require) {
    const React = require('react')
    const h = React.createElement

    const ENDPOINT = 'http://127.0.0.1:8756'
    const MAX_SECONDS = 120
    const STORAGE_KEY = 'dsh-voice-input-ru:device'
    const SILENCE_RMS = 0.002

    function explain(error) {
      const message = error && error.message ? String(error.message) : String(error)
      if (/fetch|network|Failed to fetch|ECONNREFUSED|Load failed/i.test(message)) {
        return 'Служба распознавания не отвечает'
      }
      return message
    }

    async function api(path, options = {}) {
      const response = await fetch(`${ENDPOINT}${path}`, {
        method: options.method ?? 'GET',
        headers: options.body ? { 'content-type': 'application/json' } : undefined,
        body: options.body ? JSON.stringify(options.body) : undefined,
      })
      const payload = await response.json().catch(() => ({}))
      return { response, payload }
    }

    const styles = {
      root: { display: 'inline-flex', alignItems: 'center', gap: 8 },
      status: {
        font: 'inherit',
        fontSize: 12,
        lineHeight: '16px',
        whiteSpace: 'nowrap',
        color: 'var(--dsw-alias-label-secondary, #666666)',
        maxWidth: 260,
        overflow: 'hidden',
        textOverflow: 'ellipsis',
      },
      select: {
        maxWidth: 150,
        height: 26,
        padding: '0 6px',
        borderRadius: 8,
        border: '1px solid var(--dsw-alias-border-l2-darkmode-thin, rgba(128,128,128,0.35))',
        background: 'transparent',
        color: 'var(--dsw-alias-label-secondary, #666666)',
        font: 'inherit',
        fontSize: 11,
        cursor: 'pointer',
      },
      button: {
        appearance: 'none',
        display: 'inline-flex',
        alignItems: 'center',
        justifyContent: 'center',
        width: 32,
        height: 32,
        padding: 0,
        borderRadius: 999,
        border: '1px solid var(--dsw-alias-border-l2-darkmode-thin, rgba(128,128,128,0.35))',
        background: 'transparent',
        color: 'var(--dsw-alias-label-primary, #111111)',
        cursor: 'pointer',
      },
      recording: {
        border: '1px solid var(--dsw-alias-state-error-primary, #b42318)',
        background: 'var(--dsw-alias-state-error-primary, #b42318)',
        color: '#ffffff',
      },
      busy: { opacity: 0.6, cursor: 'default' },
    }

    function MicIcon() {
      return h(
        'svg',
        {
          width: 16,
          height: 16,
          viewBox: '0 0 24 24',
          fill: 'none',
          stroke: 'currentColor',
          strokeWidth: 2,
          strokeLinecap: 'round',
          strokeLinejoin: 'round',
          'aria-hidden': 'true',
        },
        h('path', { d: 'M12 2a3 3 0 0 0-3 3v7a3 3 0 0 0 6 0V5a3 3 0 0 0-3-3z' }),
        h('path', { d: 'M19 10v2a7 7 0 0 1-14 0v-2' }),
        h('line', { x1: 12, y1: 19, x2: 12, y2: 22 }),
      )
    }

    function StopIcon() {
      return h('svg', {
        width: 14,
        height: 14,
        viewBox: '0 0 24 24',
        'aria-hidden': 'true',
        fill: 'currentColor',
      }, h('rect', { x: 6, y: 6, width: 12, height: 12, rx: 2 }))
    }

    /**
     * Microphone button for the composer activity slot. The sound itself is
     * captured by the local service, because the desktop window denies media
     * permission to the page; this component only starts and stops it.
     */
    function VoiceInput(props) {
      const inputActions = props.inputActions
      const [phase, setPhase] = React.useState('idle')
      const [message, setMessage] = React.useState('')
      const [pending, setPending] = React.useState('')
      const [seconds, setSeconds] = React.useState(0)
      const [devices, setDevices] = React.useState([])
      const [device, setDevice] = React.useState(() => {
        try {
          const stored = window.localStorage.getItem(STORAGE_KEY)
          return stored === null ? null : Number(stored)
        } catch {
          return null
        }
      })
      const anchor = React.useRef(undefined)
      const generation = React.useRef(0)
      const recording = React.useRef(false)

      React.useEffect(() => {
        let cancelled = false
        api('/devices')
          .then(({ response, payload }) => {
            if (cancelled || !response.ok) return
            const list = Array.isArray(payload.devices) ? payload.devices : []
            setDevices(list)
            setDevice(current => {
              if (current !== null && list.some(item => item.index === current)) return current
              const preferred = list.find(item => item.default) ?? list[0]
              return preferred ? preferred.index : null
            })
          })
          .catch(() => {})
        return () => { cancelled = true }
      }, [])

      const pickDevice = next => {
        setDevice(next)
        try {
          window.localStorage.setItem(STORAGE_KEY, String(next))
        } catch {
          /* private mode keeps the in-memory choice */
        }
      }

      React.useEffect(() => {
        if (phase !== 'recording' && phase !== 'transcribing') {
          setSeconds(0)
          return undefined
        }
        const started = Date.now()
        const timer = setInterval(() => {
          const value = Math.floor((Date.now() - started) / 1000)
          setSeconds(value)
          if (phase === 'recording' && value >= MAX_SECONDS) void finish()
        }, 250)
        return () => clearInterval(timer)
      }, [phase])

      React.useEffect(() => () => {
        generation.current += 1
        if (recording.current) {
          recording.current = false
          void api('/record/cancel', { method: 'POST' }).catch(() => {})
        }
      }, [])

      const insert = text => {
        const span = anchor.current === undefined
          ? (inputActions && inputActions.captureInsertion ? inputActions.captureInsertion() : undefined)
          : anchor.current
        const ok = Boolean(inputActions && inputActions.insertText && inputActions.insertText(text, span))
        anchor.current = undefined
        if (ok) {
          setPending('')
          setMessage('')
          return true
        }
        setPending(text)
        setMessage('Черновик изменился — нажмите «вставить»')
        return false
      }

      async function start() {
        if (phase === 'recording' || phase === 'transcribing' || props.locked) return
        setMessage('')
        setPending('')
        anchor.current = inputActions && inputActions.captureInsertion
          ? inputActions.captureInsertion()
          : undefined
        const run = generation.current + 1
        generation.current = run
        setPhase('requesting')
        try {
          let result = await api('/record/start', {
            method: 'POST',
            body: device === null ? {} : { device },
          })
          if (result.response.status === 409) {
            await api('/record/cancel', { method: 'POST' })
            result = await api('/record/start', {
              method: 'POST',
              body: device === null ? {} : { device },
            })
          }
          if (!result.response.ok) {
            throw new Error(result.payload && result.payload.error ? result.payload.error : `HTTP ${result.response.status}`)
          }
          if (generation.current !== run) {
            void api('/record/cancel', { method: 'POST' })
            return
          }
          recording.current = true
          setPhase('recording')
        } catch (error) {
          setPhase('idle')
          setMessage(explain(error))
        }
      }

      async function finish() {
        if (!recording.current) return
        recording.current = false
        const run = generation.current
        setPhase('transcribing')
        try {
          // The service answers 503 before it consumes the audio while the model
          // is still warming up, so ask again until it is ready.
          let result
          for (let attempt = 0; attempt < 12; attempt += 1) {
            result = await api('/record/stop?language=ru', { method: 'POST' })
            if (result.response.status === 503 && attempt < 11) {
              await new Promise(resolve => setTimeout(resolve, 3000))
              continue
            }
            break
          }
          if (generation.current !== run) return
          if (!result.response.ok) {
            throw new Error(result.payload && result.payload.error ? result.payload.error : `HTTP ${result.response.status}`)
          }
          const text = String(result.payload.text || '').trim()
          const rms = Number(result.payload.rms || 0)
          if (text === '') {
            setMessage(rms < SILENCE_RMS
              ? 'Микрофон молчит — выберите другое устройство'
              : 'Речь не распознана')
            setPhase('idle')
            return
          }
          insert(text)
          setPhase('idle')
        } catch (error) {
          if (generation.current !== run) return
          setMessage(explain(error))
          setPhase('idle')
        }
      }

      function cancel() {
        generation.current += 1
        recording.current = false
        void api('/record/cancel', { method: 'POST' }).catch(() => {})
        setPhase('idle')
        setMessage('')
      }

      React.useEffect(() => {
        if (phase !== 'recording') return undefined
        const onKey = event => {
          if (event.key === 'Escape') {
            event.preventDefault()
            cancel()
          }
        }
        document.addEventListener('keydown', onKey)
        return () => document.removeEventListener('keydown', onKey)
      }, [phase])

      if (!inputActions || !inputActions.insertText) return null

      const busy = phase === 'requesting' || phase === 'transcribing'
      const isRecording = phase === 'recording'
      const label = isRecording
        ? `● ${Math.floor(seconds / 60)}:${String(seconds % 60).padStart(2, '0')} — нажмите, чтобы остановить`
        : phase === 'requesting'
          ? 'Готовлю микрофон…'
          : phase === 'transcribing'
            ? `Распознаю… ${seconds > 0 ? `${seconds} с` : ''}`.trim()
            : message
      const current = devices.find(item => item.index === device)

      return h(
        'div',
        { style: styles.root },
        !isRecording && !busy && devices.length > 1
          ? h(
              'select',
              {
                value: device === null ? '' : String(device),
                title: current ? current.name : 'Устройство ввода',
                'aria-label': 'Микрофон для голосового ввода',
                style: styles.select,
                disabled: props.locked,
                onChange: event => pickDevice(Number(event.target.value)),
              },
              devices.map(item => h('option', { key: item.index, value: String(item.index) }, item.name)),
            )
          : null,
        label
          ? h('span', { style: styles.status, role: message ? 'alert' : 'status', title: label }, label)
          : null,
        pending
          ? h('button', {
              type: 'button',
              style: { ...styles.button, width: 'auto', padding: '0 10px', fontSize: 12 },
              onClick: () => insert(pending),
            }, 'вставить')
          : h('button', {
              type: 'button',
              title: isRecording ? 'Остановить и распознать (Esc — отменить)' : 'Голосовой ввод',
              'aria-label': isRecording ? 'Остановить запись' : 'Начать голосовой ввод',
              'aria-pressed': isRecording,
              disabled: busy || props.locked,
              style: {
                ...styles.button,
                ...(isRecording ? styles.recording : {}),
                ...(busy ? styles.busy : {}),
              },
              onClick: () => {
                if (isRecording) void finish()
                else void start()
              },
            }, busy ? h('span', { style: { fontSize: 12 } }, '…') : isRecording ? h(StopIcon) : h(MicIcon)),
      )
    }

    function apply(ctx) {
      ctx.slots.inject('conversation.input.activity', () =>
        ctx.slots.register(
          {
            name: 'conversation.input.activity',
            id: 'voice-input-ru',
            order: 10,
            inject: () => ({}),
          },
          VoiceInput,
        ),
      )
    }

    return { inject: ['slots'], apply }
  },
})
