// The names this build shows (the open edition keeps the lines after @open-replace).
export const EDITION = { full: 'unicore pro', short: 'unicore pro', mark: 'pro' }
const TERMINAL = '[unicore]'

/** What a computer's [unicore] is called by its flavor: «pro» is this app's own kind, «unicore» the terminal one. */
export const flavorName = (flavor: string) => (flavor === 'pro' ? EDITION.short : flavor ? TERMINAL : '')
