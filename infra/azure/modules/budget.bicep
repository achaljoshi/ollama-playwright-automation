// ---------------------------------------------------------------------------
// Monthly cost budget on the resource group with e-mail alerts at 50 %, 100 % of
// actual spend and 100 % of forecast. Amount is in the billing currency.
// ---------------------------------------------------------------------------

@description('Budget name.')
param name string

@description('Monthly amount in the billing currency.')
param amount int

@description('First day of the first budget month (yyyy-MM-01). Keep it fixed: it cannot change once created.')
param startDate string

@description('E-mail addresses that receive budget alerts.')
param contactEmails string[]

func notification(threshold int, thresholdType string, emails string[]) object => {
  enabled: true
  operator: 'GreaterThanOrEqualTo'
  threshold: threshold
  thresholdType: thresholdType
  contactEmails: emails
}

resource budget 'Microsoft.Consumption/budgets@2026-06-01' = {
  name: name
  properties: {
    category: 'Cost'
    amount: amount
    timeGrain: 'Monthly'
    timePeriod: {
      startDate: startDate
    }
    notifications: {
      actual50: notification(50, 'Actual', contactEmails)
      actual100: notification(100, 'Actual', contactEmails)
      forecast100: notification(100, 'Forecasted', contactEmails)
    }
  }
}
