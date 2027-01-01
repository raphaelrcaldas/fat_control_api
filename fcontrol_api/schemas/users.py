import re
from datetime import date

from pydantic import (
    BaseModel,
    ConfigDict,
    EmailStr,
    Field,
    computed_field,
    field_validator,
)

from fcontrol_api.enums.especialidade import EspecialidadeEnum
from fcontrol_api.enums.posto_grad import PostoGradEnum
from fcontrol_api.enums.quadro import QuadroEnum
from fcontrol_api.schemas.pagination import PaginatedResponse
from fcontrol_api.schemas.posto_grad import PostoGradSchema
from fcontrol_api.services.users import get_campos_pendentes
from fcontrol_api.utils.validators import (
    validar_cpf,
    validar_saram,
    validar_zimbra,
)

ULT_PROMO_DESC = (
    'Data da última promoção, somente leitura: a mais recente do histórico '
    'de promoções. Sem histórico, é a data do cadastro antigo ou vazia'
)


ANTIGUIDADE_DESC = (
    'Posição por antiguidade entre todos os usuários do sistema, somente '
    'leitura; menor é mais antigo. Serve só para ordenar: muda quando outro '
    'militar é cadastrado, promovido ou alterado'
)
ANT_REL_DESC = (
    'Antiguidade no quadro: desempata quem tem o mesmo posto e o mesmo '
    'histórico de promoções; menor é mais antigo'
)


class UserSchema(BaseModel):
    """Payload de cadastro do militar.

    A obrigatoriedade espelha as colunas NOT NULL do model `User`: só
    `p_g`, `nome_guerra` e `saram` são exigidos (`unidade` não vem do
    payload — é a org ativa de quem cadastra). Todo o resto é opcional de
    fato: o cadastro nasce enxuto e a completude é cobrada depois via
    `campos_pendentes`.

    `active` também fica de fora: o usuário é sempre criado ativo
    (`User.active` é `init=False, default=True`).
    """

    p_g: PostoGradEnum
    nome_guerra: str
    saram: str = Field(min_length=7, max_length=7)
    quadro: QuadroEnum | None = Field(
        default=None, description='Sigla do quadro do militar'
    )
    esp: EspecialidadeEnum | None = Field(
        default=None, description='Sigla da especialidade do militar'
    )
    nome_completo: str | None = None
    id_fab: str | None = Field(
        default=None,
        min_length=6,
        max_length=6,
        description='Número da identidade FAB, 6 dígitos',
    )
    cpf: str | None = None
    telefone: str | None = None
    nasc: date | None = None
    data_praca: date | None = Field(
        default=None, description='Data de praça do militar'
    )
    email_pess: EmailStr | None = None
    email_fab: EmailStr | None = None
    ant_rel: int | None = Field(default=None, gt=0, description=ANT_REL_DESC)

    model_config = ConfigDict(from_attributes=True)

    @field_validator(
        'nome_completo',
        'id_fab',
        'cpf',
        'telefone',
        'nasc',
        'data_praca',
        'email_pess',
        'email_fab',
        'ant_rel',
        mode='before',
    )
    @classmethod
    def empty_to_none(cls, v: object) -> object:
        """
        Trata string vazia como campo não preenchido.

        Formulário HTML manda `''` para input em branco (data, número,
        texto). Sem isso, deixar um campo opcional vazio viraria erro de
        tipo ("valid date"/"valid string") em vez de gravar NULL.
        """
        if isinstance(v, str) and not v.strip():
            return None
        return v

    @field_validator('esp', 'quadro', mode='before')
    @classmethod
    def normalize_upper(cls, v: str | None) -> str | None:
        """
        Normaliza especialidade/quadro para uppercase antes da validação
        do enum. Vazio equivale a não preenchido.
        """
        if isinstance(v, str):
            return v.strip().upper() or None
        return v

    @field_validator('id_fab')
    @classmethod
    def validate_id_fab(cls, v: str | None) -> str | None:
        """
        Valida que id_fab contém apenas dígitos.
        """
        if v is not None and not v.isdigit():
            raise ValueError('ID FAB deve conter apenas dígitos')
        return v

    @field_validator('saram')
    @classmethod
    def validate_saram(cls, v: str | None) -> str | None:
        """
        Valida o dígito verificador do SARAM.
        Usa algoritmo módulo 11 com pesos de 2 a 7.
        """
        if v is not None:
            if not v.isdigit():
                raise ValueError('SARAM deve conter apenas dígitos')
            if not validar_saram(v):
                raise ValueError('SARAM inválido')
        return v

    @field_validator('cpf')
    @classmethod
    def validate_cpf(cls, v: str | None) -> str | None:
        """
        Valida o CPF brasileiro (campo opcional).
        """
        if v is not None and not validar_cpf(v):
            raise ValueError('CPF inválido')
        return v

    @field_validator('telefone')
    @classmethod
    def validate_telefone(cls, v: str | None) -> str | None:
        """
        Valida que telefone contém 10 ou 11 dígitos.
        """
        if v is not None:
            digits = re.sub(r'\D', '', v)
            if len(digits) not in {10, 11}:
                raise ValueError('Telefone deve conter 10 ou 11 dígitos')
        return v

    @field_validator('email_fab')
    @classmethod
    def validate_email_fab(cls, v: str | None) -> str | None:
        """
        Valida que o email FAB (Zimbra) termina com @fab.mil.br.
        """
        if v is not None and not validar_zimbra(v):
            raise ValueError('Email FAB deve terminar com @fab.mil.br')
        return v


class UserUpdate(UserSchema):
    """Schema para atualização parcial do usuário.

    Herda campos e validadores de `UserSchema`, relaxando os três campos
    obrigatórios do cadastro: no PATCH nada é exigido, e só os campos
    presentes no corpo são gravados (`exclude_unset` no router). Enviar
    `null` num campo opcional o limpa, exceto `p_g`, `nome_guerra`, `saram`
    e `active` (colunas NOT NULL): omitir é válido, `null` é rejeitado.
    """

    p_g: PostoGradEnum | None = None
    nome_guerra: str | None = None
    saram: str | None = Field(default=None, min_length=7, max_length=7)
    active: bool | None = Field(
        default=None,
        description=(
            'Usuário ativo; `false` desativa também os vínculos de tripulante'
        ),
    )

    @field_validator('p_g', 'nome_guerra', 'saram', 'active')
    @classmethod
    def rejeitar_nulo(cls, v):
        if v is None:
            raise ValueError('não pode ser nulo')
        return v


class UserPromoCreate(BaseModel):
    """Lançamento de uma promoção no histórico de carreira."""

    p_g: PostoGradEnum = Field(description='Posto ou graduação alcançado')
    data_promo: date = Field(
        description='Data da promoção; até hoje, no horário de Brasília'
    )


class UserPromoPublic(BaseModel):
    id: int
    user_id: int
    p_g: PostoGradEnum = Field(description='Posto ou graduação alcançado')
    posto: PostoGradSchema
    data_promo: date = Field(description='Data da promoção')

    model_config = ConfigDict(from_attributes=True)


class UserFull(UserSchema):
    posto: PostoGradSchema
    # Unidade é leitura-apenas: definida na criação (org ativa) e imutável
    # via update. Fica fora de UserSchema (payload de criação) e reaparece
    # aqui só para exibição.
    unidade: str
    # Idem `active`: não entra no cadastro (nasce ativo), mas é exibido e
    # editável via UserUpdate.
    active: bool
    ult_promo: date | None = Field(default=None, description=ULT_PROMO_DESC)

    @computed_field
    @property
    def campos_pendentes(self) -> list[str]:
        """Campos de cadastro ainda não preenchidos (vide service)."""
        return get_campos_pendentes(self)


class UserPublic(BaseModel):
    id: int
    p_g: PostoGradEnum
    posto: PostoGradSchema
    quadro: QuadroEnum | None = None
    esp: EspecialidadeEnum | None = None
    id_fab: str | None
    nome_guerra: str
    saram: str
    nome_completo: str | None = None
    active: bool
    unidade: str
    telefone: str | None = None
    ult_promo: date | None = Field(default=None, description=ULT_PROMO_DESC)
    ant_rel: int | None = Field(default=None, description=ANT_REL_DESC)
    # Opcional porque este schema também chega em payload (missões), onde o
    # valor é ignorado; na resposta vem sempre.
    antiguidade: int | None = Field(default=None, description=ANTIGUIDADE_DESC)
    promocoes: list[UserPromoPublic] = []
    model_config = ConfigDict(from_attributes=True)


EXPORT_MAX_IDS = 1000


class UserExportRequest(BaseModel):
    """Ids selecionados no carrinho do exportador.

    O teto existe porque a seleção é manual e o endpoint devolve o cadastro
    inteiro de cada militar: sem `max_length`, um id repetido em laço viraria
    dump do efetivo com CPF e e-mail numa requisição só.
    """

    ids: list[int] = Field(min_length=1, max_length=EXPORT_MAX_IDS)


class UserExport(BaseModel):
    """Identidade completa de um militar, para a planilha do exportador.

    É o `UserFull` sem o que não vira coluna (`posto`, `active`,
    `campos_pendentes`) e com os campos que o `UserPublic` da listagem não
    carrega — `nasc`, `data_praca`, `cpf` e os e-mails. Eles só trafegam
    aqui, sob `users.export`, e não em toda carga de página de toda tela.
    """

    id: int
    p_g: PostoGradEnum
    quadro: QuadroEnum | None = None
    esp: EspecialidadeEnum | None = None
    nome_guerra: str
    nome_completo: str | None = None
    saram: str
    id_fab: str | None = None
    unidade: str
    cpf: str | None = None
    telefone: str | None = None
    email_fab: str | None = None
    email_pess: str | None = None
    nasc: date | None = None
    data_praca: date | None = None
    ult_promo: date | None = None
    ant_rel: int | None = None

    model_config = ConfigDict(from_attributes=True)


class PwdSchema(BaseModel):
    new_pwd: str = Field(
        min_length=8,
        max_length=128,
        description=(
            '8 a 128 caracteres, com maiúscula, minúscula, dígito e '
            'caractere especial'
        ),
    )

    @field_validator('new_pwd')
    @classmethod
    def validate_password_strength(cls, v: str) -> str:
        """
        Valida a força da senha.
        Requisitos:
        - Mínimo 8 caracteres
        - Pelo menos 1 letra maiúscula
        - Pelo menos 1 letra minúscula
        - Pelo menos 1 dígito
        - Pelo menos 1 caractere especial
        """
        errors = []

        if not re.search(r'[A-Z]', v):
            errors.append('pelo menos 1 letra maiúscula')

        if not re.search(r'[a-z]', v):
            errors.append('pelo menos 1 letra minúscula')

        if not re.search(r'\d', v):
            errors.append('pelo menos 1 dígito')

        if not re.search(r'[!@#$%^&*(),.?":{}|<>_\-+=\[\]\\\/`~]', v):
            errors.append('pelo menos 1 caractere especial (!@#$%^&*...)')

        if errors:
            raise ValueError(f'Senha deve conter: {", ".join(errors)}')

        return v


class Permission(BaseModel):
    name: str
    resource: str


class OrgScope(BaseModel):
    # organizacao_id None = escopo de sistema; role são os papéis naquela org.
    organizacao_id: str | None
    sigla: str | None
    nome: str | None
    role: str
    # Tema de cor de marca do tenant. 'red' (default do produto) quando o
    # escopo não tem tenant associado (ex: escopo de sistema).
    tema: str = 'red'
    # Lema da org, exibido na tela de carregamento. '' = não definida.
    saudacao: str = ''


class UserProfile(BaseModel):
    id: int
    posto: str
    nome_guerra: str
    role: str | None
    roles: list[str] = []
    permissions: list[Permission]
    active_org: str | None = None
    orgs: list[OrgScope] = []

    model_config = ConfigDict(from_attributes=True)


class UserPublicPaginated(PaginatedResponse[UserPublic]):
    """Resposta paginada de usuários públicos."""

    pass
