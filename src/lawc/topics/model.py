"""The list of law topics: an id, two names and a line on what belongs there.

The ids never change, because customers name them. The names in English, the lines and the order
are part of what the model reads (`lawc.topics.jev`): another word there can change its answers,
so it needs a new test first (docs/specs/270102-law-topics.md, sections 2 and 8).
"""

from dataclasses import dataclass


@dataclass(frozen=True, slots=True)
class Topic:
    id: str
    en: str
    nl: str
    covers: str
    """What belongs there, as the model reads it."""


TOPICS: tuple[Topic, ...] = (
    Topic(
        "government",
        "Constitution and government",
        "Staat en bestuur",
        "how the state, provinces, municipalities and public bodies are organised, their "
        "powers and mandates, elections, administrative law, human rights",
    ),
    Topic(
        "foreign",
        "Foreign affairs and sanctions",
        "Buitenlandse zaken en sancties",
        "relations with other countries, treaties, international organisations, sanctions, "
        "development aid",
    ),
    Topic(
        "migration",
        "Migration and nationality",
        "Migratie en nationaliteit",
        "visas, asylum, residence, border control, nationality",
    ),
    Topic(
        "security",
        "Public safety and defence",
        "Veiligheid en defensie",
        "police, fire service, disasters, public order, intelligence, the armed forces",
    ),
    Topic(
        "criminal",
        "Criminal law",
        "Strafrecht",
        "crimes, penalties, prosecution, prisons, fighting crime",
    ),
    Topic(
        "courts",
        "Courts and procedure",
        "Rechtspraak en procesrecht",
        "courts, judges, procedure, notices of court cases, lawyers, bailiffs, legal aid, "
        "disciplinary law",
    ),
    Topic(
        "civil",
        "Civil and family law",
        "Burgerlijk recht en familierecht",
        "contracts, liability, property, family, children, inheritance",
    ),
    Topic(
        "business",
        "Business and company law",
        "Ondernemingen en ondernemingsrecht",
        "companies, chambers of commerce, accounting, support for business and industry",
    ),
    Topic(
        "insolvency",
        "Insolvency and restructuring",
        "Insolventie en herstructurering",
        "bankruptcy, suspension of payments, debt restructuring, winding up of firms and banks",
    ),
    Topic(
        "competition",
        "Competition and state aid",
        "Mededinging en staatssteun",
        "mergers, cartels, abuse of market power, state aid",
    ),
    Topic(
        "procurement",
        "Public procurement",
        "Aanbesteding",
        "public tenders, concessions, the rules for buying by public bodies",
    ),
    Topic(
        "finance",
        "Banking and financial markets",
        "Banken en financiële markten",
        "banks, investment, securities, payment services, and their supervision",
    ),
    Topic(
        "insurance",
        "Insurance",
        "Verzekeringen",
        "insurers, insurance contracts and products, and their supervision; not social insurance",
    ),
    Topic(
        "tax",
        "Tax",
        "Belastingen",
        "taxes and levies, and the tax authority",
    ),
    Topic(
        "customs",
        "Customs and trade",
        "Douane en handel",
        "customs duties, tariffs, import, export, trade measures",
    ),
    Topic(
        "economy",
        "Economic policy and public finance",
        "Economisch beleid en overheidsfinanciën",
        "economic and monetary policy, public budgets and accounts, funds, statistics, "
        "exchange rates",
    ),
    Topic(
        "employment",
        "Employment",
        "Arbeid",
        "working conditions, pay, collective agreements, the employment of civil servants, "
        "safety at work",
    ),
    Topic(
        "social",
        "Social security",
        "Sociale zekerheid",
        "benefits, social insurance, allowances, child care, youth care and social support",
    ),
    Topic(
        "pensions",
        "Pensions",
        "Pensioenen",
        "old-age, survivors' and occupational pensions, pension funds",
    ),
    Topic(
        "health",
        "Health and medicines",
        "Gezondheid en geneesmiddelen",
        "health care and its payment, public health, medicines, medical devices, health "
        "professions",
    ),
    Topic(
        "food",
        "Agriculture, fisheries and food",
        "Landbouw, visserij en voedsel",
        "farming, animals, plants, manure, fisheries, food safety, protected food names",
    ),
    Topic(
        "products",
        "Consumers and product rules",
        "Consumenten en producteisen",
        "consumer protection, safety and technical requirements of products, chemicals, "
        "standards, gambling",
    ),
    Topic(
        "environment",
        "Environment, nature and water",
        "Milieu, natuur en water",
        "pollution, waste, climate, nature, water management",
    ),
    Topic(
        "energy",
        "Energy",
        "Energie",
        "electricity, gas, oil, heat, renewable and nuclear energy",
    ),
    Topic(
        "housing",
        "Real estate, building and planning",
        "Vastgoed, bouwen en ruimtelijke ordening",
        "land use plans, building and its permits, housing, rent, land registry, expropriation",
    ),
    Topic(
        "transport",
        "Transport",
        "Verkeer en vervoer",
        "roads, traffic, rail, shipping, aviation, vehicles",
    ),
    Topic(
        "privacy",
        "Privacy and data protection",
        "Privacy en gegevensbescherming",
        "personal data, data protection authorities, confidentiality of communication",
    ),
    Topic(
        "digital",
        "Telecoms and digital services",
        "Telecom en digitale diensten",
        "telecommunications, internet, online platforms, artificial intelligence, "
        "cybersecurity, digital government",
    ),
    Topic(
        "ip",
        "Intellectual property",
        "Intellectuele eigendom",
        "patents, trade marks, copyright, designs",
    ),
    Topic(
        "education",
        "Education and science",
        "Onderwijs en wetenschap",
        "schools, universities, training, research",
    ),
    Topic(
        "culture",
        "Culture, media and sport",
        "Cultuur, media en sport",
        "arts, heritage, archives, media, sport, recreation, honours",
    ),
)

TOPIC_IDS: tuple[str, ...] = tuple(topic.id for topic in TOPICS)
