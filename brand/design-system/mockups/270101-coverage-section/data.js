// The mockup's figures, all real, as of 1 January 2027 15:25 CET. Where each comes from: README.md.
// Totals at the end of each day. b = Dutch laws and regulations, o = Dutch gazettes and
// parliamentary papers, e = EU legislation and the Official Journal.
window.COV = {
  start: '2026-12-14',
  days: [
    // b, o, e, portals, fields, checks, tests, updates
    [0, 0, 0, 0, 10, 8, 864, 10],
    [0, 0, 0, 0, 45, 8, 1537, 19],
    [28, 0, 0, 0, 45, 8, 1601, 22],
    [28, 315, 0, 0, 45, 8, 1725, 30],
    [28, 315, 0, 0, 46, 9, 1768, 31],
    [27747, 315, 18653, 0, 46, 9, 1775, 34],
    [37643, 315, 18653, 0, 46, 9, 1775, 35],
    [47177, 315, 18653, 1, 46, 9, 1858, 44],
    [47177, 315, 18653, 1, 46, 9, 1910, 46],
    [47177, 315, 18653, 1, 46, 9, 1934, 48],
    [47177, 87739, 18653, 2, 46, 9, 1980, 51],
    [47177, 87739, 18653, 2, 46, 9, 2003, 53],
    [47177, 87739, 18653, 2, 46, 9, 2061, 56],
    [47177, 87739, 42508, 2, 46, 9, 2154, 62],
    [47177, 87739, 42508, 2, 46, 9, 2536, 73],
    [47210, 87565, 46632, 2, 46, 9, 2718, 80],
    [47218, 87752, 46887, 3, 50, 9, 2927, 94],
    [47224, 87902, 46907, 3, 51, 9, 3410, 103],
    [47473, 88001, 46909, 3, 51, 9, 3608, 108],
  ].map(([b, o, e, portals, fields, checks, tests, updates]) => ({ b, o, e, docs: b + o + e, portals, fields, checks, tests, updates })),
  sources: [
    { k: 'b', name: 'Dutch laws and regulations', holds: 'Acts, decrees, ministerial regulations, treaties', live: 7, texts: 150822 },
    { k: 'o', name: 'Dutch gazettes and parliamentary papers', holds: 'Staatsblad, Staatscourant, Tractatenblad, papers of the Tweede Kamer', live: 10, texts: 88001 },
    { k: 'e', name: 'EU legislation and the Official Journal', holds: 'Regulations, directives, decisions, consolidated texts', live: 16, texts: 212969 },
  ],
  miles: [
    [0, 'Day one', 'The first line of code'],
    [1, 'API, webhooks, guides and web app', 'The change feed and signed webhooks, one day later'],
    [7, 'Dutch law, every day', 'The first portal goes live'],
    [10, '150,000 documents', 'The Dutch gazettes go live, and the count passes 150,000'],
    [16, 'EU law, every day', 'The third portal goes live, in four languages'],
    [17, 'constanto.eu', 'The service gets its name and its own address'],
  ],
}
