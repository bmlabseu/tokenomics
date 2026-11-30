import { describe, expect, it } from 'vitest'

import { modelSummary, OTHER, providerOf, shortModel } from './series'

describe('shortModel', () => {
  it('drops the dated snapshot suffix and the claude- prefix', () => {
    expect(shortModel('claude-opus-5-20260401')).toBe('opus-5')
    expect(shortModel('claude-sonnet-4-6-20260115')).toBe('sonnet-4-6')
  })

  it('keeps a hosting marker on a Bedrock model id rather than unwrapping it', () => {
    expect(shortModel('anthropic.claude-sonnet-4-6-v1:0')).toBe('sonnet-4-6 · Bedrock')
    expect(shortModel('mistral.mistral-large-2512-v1:0')).toBe('mistral-large-2512 · Bedrock')
  })

  it('leaves an id it does not recognise alone', () => {
    expect(shortModel('gpt-5.4')).toBe('gpt-5.4')
  })

  it('never collapses a direct id and its Bedrock twin onto the same label', () => {
    const direct = shortModel('claude-sonnet-4-6-20260115')
    const bedrock = shortModel('anthropic.claude-sonnet-4-6-v1:0')
    expect(direct).toBe('sonnet-4-6')
    expect(bedrock).toBe('sonnet-4-6 · Bedrock')
    expect(direct).not.toBe(bedrock)

    const mistralDirect = shortModel('mistral-large-2512')
    const mistralBedrock = shortModel('mistral.mistral-large-2512-v1:0')
    expect(mistralDirect).toBe('mistral-large-2512')
    expect(mistralBedrock).toBe('mistral-large-2512 · Bedrock')
    expect(mistralDirect).not.toBe(mistralBedrock)
  })
})

describe('the folded tail', () => {
  it('never reaches a legend verbatim', () => {
    expect(shortModel(OTHER)).toBe('Other')
    expect(providerOf(OTHER)).toBe('Other')
    expect(modelSummary([OTHER])).toBe('Other')
  })

  it('does not swallow a model that merely mentions other', () => {
    expect(shortModel('other-model-9')).toBe('other-model-9')
  })
})

describe('providerOf', () => {
  it('reads a Bedrock id as Bedrock, not as the vendor behind it', () => {
    expect(providerOf('anthropic.claude-sonnet-4-6-v1:0')).toBe('Bedrock')
    expect(providerOf('mistral.mistral-large-2512-v1:0')).toBe('Bedrock')
  })

  it('does not mistake a dotted version for a Bedrock namespace', () => {
    expect(providerOf('gemini-2.5-pro')).toBe('Gemini')
    expect(providerOf('mistral-large-2512')).toBe('Mistral')
  })
})

describe('modelSummary', () => {
  it('names the models when one vendor served them all', () => {
    expect(modelSummary(['claude-opus-5-20260401', 'claude-haiku-4-5-20251001'])).toBe(
      'opus-5, haiku-4-5',
    )
  })

  it('names the vendors when the row is mixed', () => {
    expect(modelSummary(['claude-opus-5-20260401', 'anthropic.claude-sonnet-4-6-v1:0'])).toBe(
      'Claude, Bedrock',
    )
  })

  it('has nothing to say about an empty row', () => {
    expect(modelSummary([])).toBe('—')
  })
})
