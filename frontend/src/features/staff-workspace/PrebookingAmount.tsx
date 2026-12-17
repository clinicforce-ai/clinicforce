import { useEffect, useRef } from 'react'

const currency = new Intl.NumberFormat('en-US', { style: 'currency', currency: 'USD' })

export default function PrebookingAmount({
  amount,
  message,
}: {
  amount: number | null
  message: string
}) {
  const card = useRef<HTMLDivElement>(null)

  useEffect(() => {
    card.current?.focus()
  }, [])

  return (
    <div className="prebooking-cost-card is-patient" ref={card} tabIndex={-1} role="status">
      <span>Amount to pay at the visit</span>
      <strong>{amount === null ? 'Not calculated' : currency.format(amount / 100)}</strong>
      <small>{message}</small>
    </div>
  )
}
