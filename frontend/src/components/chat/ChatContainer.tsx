'use client'

import { useState, useEffect, useRef, useCallback } from 'react'
import type {
  ChatMessage,
  ChatMode,
  ChatState,
  LLMHealthStatus,
  LLMHistoryTurn,
} from '@/lib/chat/types'
import { createInitialState, processNodeEntry, processUserAction } from '@/lib/chat/chatEngine'
import { fetchChatHealth, streamLLM } from '@/lib/chat/apiAdapters'
import MessageBubble from './MessageBubble'
import ChatTextInput from './ChatTextInput'
import ChatTypingIndicator from './ChatTypingIndicator'

const LLM_EXAMPLE_PROMPTS = [
  'Can you show me the top drugs across all platforms and their prevalence?',
  'Compare Reddit and TikTok drug trends and engagement.',
  'What are the most common behavioral settings and outcomes in TikTok videos?',
]

export default function ChatContainer() {
  const [chatMode, setChatMode] = useState<ChatMode>('guided')
  const [chatState, setChatState] = useState<ChatState>(createInitialState())
  const [initialized, setInitialized] = useState(false)

  const [llmMessages, setLlmMessages] = useState<ChatMessage[]>([])
  const [llmLoading, setLlmLoading] = useState(false)
  const [llmStreaming, setLlmStreaming] = useState(false)
  const [llmHealth, setLlmHealth] = useState<LLMHealthStatus | null>(null)

  const messagesEndRef = useRef<HTMLDivElement>(null)
  const abortControllerRef = useRef<AbortController | null>(null)
  const llmMessagesRef = useRef<ChatMessage[]>(llmMessages)
  const llmErrorIdsRef = useRef<Set<string>>(new Set())
  const llmStreamingRef = useRef(false)

  useEffect(() => {
    llmMessagesRef.current = llmMessages
  }, [llmMessages])

  // Initialize Guided Explorer with the root greeting
  useEffect(() => {
    if (!initialized) {
      setInitialized(true)
      const init = async () => {
        const state = createInitialState()
        const newState = await processNodeEntry(state)
        setChatState(newState)
      }
      init()
    }
  }, [initialized])

  // Abort any in-flight stream on unmount
  useEffect(() => {
    return () => {
      abortControllerRef.current?.abort()
    }
  }, [])

  const checkHealth = useCallback(async () => {
    setLlmHealth(null)
    const status = await fetchChatHealth()
    setLlmHealth(status)
  }, [])

  // Check Ollama connectivity when switching to AI Chat mode
  useEffect(() => {
    if (chatMode === 'llm') {
      checkHealth()
    }
  }, [chatMode, checkHealth])

  const activeMessages = chatMode === 'guided' ? chatState.messages : llmMessages
  const activeLoading = chatMode === 'guided' ? chatState.isLoading : llmLoading

  // Auto-scroll to bottom on new messages or mode changes
  useEffect(() => {
    messagesEndRef.current?.scrollIntoView({ behavior: 'smooth' })
  }, [activeMessages, activeLoading, chatMode])

  const sendLlmMessage = useCallback(
    async (rawText: string) => {
      const text = rawText.trim()
      if (!text || llmStreamingRef.current) return

      const history: LLMHistoryTurn[] = llmMessagesRef.current
        .filter(
          (m) =>
            !llmErrorIdsRef.current.has(m.id) &&
            m.text.trim().length > 0
        )
        .slice(-12)
        .map((m) => ({
          role: m.sender === 'user' ? 'user' : 'assistant',
          content: m.text,
        }))

      const userMessage: ChatMessage = {
        id: crypto.randomUUID(),
        sender: 'user',
        text,
        timestamp: new Date(),
      }

      setLlmMessages((prev) => [...prev, userMessage])
      setLlmLoading(true)
      setLlmStreaming(true)
      llmStreamingRef.current = true

      const controller = new AbortController()
      abortControllerRef.current = controller

      const assistantId = crypto.randomUUID()
      let receivedToken = false

      try {
        await streamLLM(
          {
            question: text,
            context: {
              platform: chatState.context.selectedPlatform,
              drug: chatState.context.selectedDrug,
              timePeriod: chatState.context.selectedTimePeriod,
            },
            history,
            mode: 'llm',
          },
          {
            onToken: (delta) => {
              if (!delta) return
              if (!receivedToken) {
                receivedToken = true
                setLlmLoading(false)
                setLlmMessages((prev) => [
                  ...prev,
                  {
                    id: assistantId,
                    sender: 'bot',
                    text: delta,
                    timestamp: new Date(),
                    disableTypewriter: true,
                  },
                ])
              } else {
                setLlmMessages((prev) =>
                  prev.map((m) =>
                    m.id === assistantId ? { ...m, text: m.text + delta } : m
                  )
                )
              }
            },
            onDone: () => {
              setLlmLoading(false)
              setLlmStreaming(false)
              llmStreamingRef.current = false

              if (!receivedToken) {
                setLlmMessages((prev) => [
                  ...prev,
                  {
                    id: assistantId,
                    sender: 'bot',
                    text: "I couldn't generate a response. Please try rephrasing your question.",
                    timestamp: new Date(),
                    disableTypewriter: true,
                  },
                ])
              }
            },
            onError: () => {
              setLlmLoading(false)
              setLlmStreaming(false)
              llmStreamingRef.current = false
              const errId = crypto.randomUUID()
              llmErrorIdsRef.current.add(errId)

              setLlmMessages((prev) => [
                ...prev,
                {
                  id: errId,
                  sender: 'bot',
                  text: '**Unable to reach the AI service.** Please try again in a moment.',
                  timestamp: new Date(),
                  disableTypewriter: true,
                },
              ])
            },
          },
          controller.signal
        )
      } finally {
        if (abortControllerRef.current === controller) {
          abortControllerRef.current = null
        }
        setLlmLoading(false)
        setLlmStreaming(false)
        llmStreamingRef.current = false
      }
    },
    [chatState.context]
  )

  const handleOptionSelect = useCallback(
    async (value: string, label: string) => {
      if (chatMode === 'llm') {
        await sendLlmMessage(value)
        return
      }
      setChatState((prev) => ({ ...prev, isLoading: true }))
      try {
        const newState = await processUserAction(chatState, {
          type: 'select_option',
          value,
          label,
        })
        setChatState(newState)
      } catch {
        setChatState((prev) => ({ ...prev, isLoading: false }))
      }
    },
    [chatMode, chatState, sendLlmMessage]
  )

  const handleTextSubmit = useCallback(
    async (text: string) => {
      if (chatMode === 'llm') {
        await sendLlmMessage(text)
        return
      }
      setChatState((prev) => ({ ...prev, isLoading: true }))
      try {
        const newState = await processUserAction(chatState, {
          type: 'submit_text',
          value: text,
        })
        setChatState(newState)
      } catch {
        setChatState((prev) => ({ ...prev, isLoading: false }))
      }
    },
    [chatMode, chatState, sendLlmMessage]
  )

  const handleNewConversation = useCallback(async () => {
    if (chatMode === 'llm') {
      abortControllerRef.current?.abort()
      abortControllerRef.current = null
      setLlmLoading(false)
      setLlmStreaming(false)
      llmStreamingRef.current = false
      llmErrorIdsRef.current.clear()
      setLlmMessages([])
      return
    }
    const state = createInitialState()
    const newState = await processNodeEntry(state)
    setChatState(newState)
  }, [chatMode])

  const lastBotMessageIndex = activeMessages.reduce(
    (last, msg, i) => (msg.sender === 'bot' ? i : last),
    -1
  )

  return (
    <div className="flex flex-col h-full bg-gray-50">
      {/* Header */}
      <div className="flex flex-wrap items-center justify-between gap-3 px-6 py-4 bg-white border-b">
        <div className="flex items-center space-x-3">
          <div className="w-10 h-10 bg-purple-600 rounded-lg flex items-center justify-center">
            <svg className="w-6 h-6 text-white" fill="none" stroke="currentColor" viewBox="0 0 24 24">
              <path strokeLinecap="round" strokeLinejoin="round" strokeWidth={2} d="M8 10h.01M12 10h.01M16 10h.01M9 16H5a2 2 0 01-2-2V6a2 2 0 012-2h14a2 2 0 012 2v8a2 2 0 01-2 2h-5l-5 5v-5z" />
            </svg>
          </div>
          <div>
            <h1 className="text-lg font-bold text-gray-900">SPAR-KG Assistant</h1>
            {chatMode === 'guided' ? (
              <p className="text-xs text-gray-500">Drug trend analysis & insights</p>
            ) : (
              <div className="flex items-center space-x-1.5 text-xs">
                <span
                  className={`inline-block w-2 h-2 rounded-full ${
                    llmHealth === null
                      ? 'bg-gray-400 animate-pulse'
                      : llmHealth.status === 'connected'
                        ? 'bg-green-500'
                        : 'bg-amber-500'
                  }`}
                />
                {llmHealth === null ? (
                  <span className="text-gray-500">Checking AI status...</span>
                ) : llmHealth.status === 'connected' ? (
                  <span className="text-green-700 font-medium">AI Online</span>
                ) : (
                  <button
                    type="button"
                    onClick={checkHealth}
                    className="text-amber-700 hover:underline font-medium"
                  >
                    AI Offline · Retry
                  </button>
                )}
              </div>
            )}
          </div>
        </div>

        <div className="flex items-center space-x-3">
          {/* Mode Toggle */}
          <div
            role="tablist"
            aria-label="Chat mode"
            className="inline-flex items-center bg-gray-100 p-1 rounded-lg border border-gray-200"
          >
            <button
              type="button"
              role="tab"
              aria-selected={chatMode === 'guided'}
              onClick={() => setChatMode('guided')}
              className={`px-3 py-1.5 text-xs font-medium rounded-md transition-colors ${
                chatMode === 'guided'
                  ? 'bg-white text-purple-700 shadow-sm'
                  : 'text-gray-600 hover:text-gray-900'
              }`}
            >
              Guided Explorer
            </button>
            <button
              type="button"
              role="tab"
              aria-selected={chatMode === 'llm'}
              onClick={() => setChatMode('llm')}
              className={`px-3 py-1.5 text-xs font-medium rounded-md transition-colors ${
                chatMode === 'llm'
                  ? 'bg-white text-purple-700 shadow-sm'
                  : 'text-gray-600 hover:text-gray-900'
              }`}
            >
              AI Chat
            </button>
          </div>

          <button
            type="button"
            onClick={handleNewConversation}
            className="px-4 py-2 text-sm font-medium text-purple-600 bg-purple-50 rounded-lg hover:bg-purple-100 transition-colors"
          >
            New Conversation
          </button>
        </div>
      </div>

      {/* Messages */}
      <div className="flex-1 overflow-y-auto py-4">
        {chatMode === 'llm' && llmMessages.length === 0 && !llmLoading ? (
          <div className="flex flex-col items-center justify-center h-full px-6 text-center">
            <div className="w-12 h-12 rounded-2xl bg-purple-100 text-purple-600 flex items-center justify-center mb-4">
              <svg className="w-6 h-6" fill="none" stroke="currentColor" viewBox="0 0 24 24">
                <path
                  strokeLinecap="round"
                  strokeLinejoin="round"
                  strokeWidth={2}
                  d="M8 10h.01M12 10h.01M16 10h.01M9 16H5a2 2 0 01-2-2V6a2 2 0 012-2h14a2 2 0 012 2v8a2 2 0 01-2 2h-5l-5 5v-5z"
                />
              </svg>
            </div>
            <h2 className="text-xl font-semibold text-gray-900">SPAR-KG AI Chat</h2>
            <p className="mt-1.5 max-w-md text-sm text-gray-500">
              Ask anything about Reddit, TikTok, and YouTube drug trends, cross-platform
              comparisons, categories, or TikTok behavioral patterns.
            </p>
            <div className="mt-6 w-full max-w-lg rounded-xl bg-white/80 border border-gray-200/80 px-5 py-4 text-left">
              <p className="text-xs font-medium uppercase tracking-wider text-gray-400 mb-2.5">
                Example questions
              </p>
              <ul className="space-y-2 text-sm text-gray-500">
                {LLM_EXAMPLE_PROMPTS.map((example) => (
                  <li key={example} className="leading-relaxed">
                    &ldquo;{example}&rdquo;
                  </li>
                ))}
              </ul>
            </div>
          </div>
        ) : (
          <>
            {activeMessages.map((msg, i) => (
              <MessageBubble
                key={msg.id}
                message={msg}
                onOptionSelect={handleOptionSelect}
                isLatest={i === lastBotMessageIndex && !(chatMode === 'llm' && llmStreaming)}
              />
            ))}

            {activeLoading && <ChatTypingIndicator />}

            <div ref={messagesEndRef} />
          </>
        )}
      </div>

      {/* Text input — always visible */}
      <ChatTextInput
        onSubmit={handleTextSubmit}
        placeholder={
          chatMode === 'guided'
            ? 'Type your question...'
            : llmMessages.length === 0
              ? 'Ask SPAR-KG AI anything about the data...'
              : 'Ask a follow-up question...'
        }
        disabled={chatMode === 'guided' ? chatState.isLoading : llmStreaming}
      />
    </div>
  )
}
