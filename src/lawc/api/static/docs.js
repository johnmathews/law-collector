/*
 * The API reference at /docs: Scalar, vendored under /static/scalar/ (docs/api.md §8).
 * It reads the OpenAPI description from this app. Every option that would call one of
 * Scalar's own services is off, and the page's Content-Security-Policy blocks any other
 * host anyway.
 */
Scalar.createApiReference('#app', {
  url: '/v1/openapi.json',
  telemetry: false,
  agent: { disabled: true },
  mcp: { disabled: true },
  showDeveloperTools: 'never',
  persistAuth: false,
  authentication: { preferredSecurityScheme: 'apiKey' },
  defaultOpenAllTags: true,
  // The page's own <title>, which has the product's name (lawc.product).
  metaData: { title: document.title },
})
