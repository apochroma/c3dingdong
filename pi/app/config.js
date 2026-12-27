// Konfiguration der App, wenn der Pi sie selbst ausliefert. Enthält absichtlich keinen Token:
// Den gibt man auf jedem Gerät einmal ein.
window.INTERCOM_CONFIG = {
  app: true,
  sites: [{ name: "Lautsprecher", url: new URL("..", location.href).href }],
};
