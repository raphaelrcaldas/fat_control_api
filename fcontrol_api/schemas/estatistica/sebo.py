from datetime import date

from pydantic import BaseModel, ConfigDict


class SeboVoo(BaseModel):
    """Dados de voo agregados."""

    h_ano: int
    dsv: int | None
    data_ult_voo: date | None


class SeboCartoes(BaseModel):
    """Cartoes de validade (Aeromedica, SegVoo, Inteligencia, Instrucao)."""

    # Aeromedica
    cemal: date | None = None
    tovn: date | None = None
    imae: date | None = None

    # Seguranca de Voo
    crm: date | None = None

    # Inteligencia
    val_pass: date | None = None
    val_visa: date | None = None

    # Instrucao (pilotos)
    cvi: date | None = None
    ptai: date | None = None


class SeboTripOut(BaseModel):
    """Dados agregados do Pau de Sebo por tripulante."""

    trip_id: int
    p_g: str
    nome_guerra: str
    trig: str
    func: str
    oper: str
    active: bool
    # Regra de recência de `services/restricoes`: OE-3, Obs SAR e aluno não
    # desadaptam, e o recorte só de O3 também não. Falso = DSV sem alerta.
    elegivel_desadaptacao: bool
    voo: SeboVoo
    cartoes: SeboCartoes

    model_config = ConfigDict(from_attributes=True)
