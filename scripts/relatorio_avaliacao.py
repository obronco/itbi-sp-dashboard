"""Calibração congelada e monitoramento. Usar a pasta impressa pelo gerador."""
import json
import sys
from pathlib import Path
import numpy as np
import pandas as pd
import duckdb
import testar_hierarquia as t
from testar_hierarquia import metricas, intervalo

CLASSES = ['0','1','2','3-4','5-9','10-19','20+']


def calibrar(g):
    r = g.real/g.hierarquia
    if len(g)<200 or g.predio.nunique()<30:
        return None
    return dict(n=len(g),enderecos=g.predio.nunique(),quantis=r.quantile([.1,.25,.75,.9]).tolist(),
                erro_mediano=float((1/r-1).abs().median()),vies=float((1/r-1).median()))


def relatorio(path):
    t.SEMENTE=int(path.name.split("-")[-2])
    df=duckdb.read_parquet(str(path/'previsoes.parquet')).df()
    df['real']=df.preco_total/df.area
    df['hierarquia']=df.estimativa
    df['sem_peso']=df.pred.where(df.externo.notna()).fillna(df.atual)
    df['grupo']=pd.cut(df.n,[-1,0,1,2,4,9,19,np.inf],labels=CLASSES).astype(str)+'/'+df.nivel
    df['trimestre']=df.dia.dt.to_period('Q').astype(str)
    linhas=[]
    modelos={}
    for ano, fim in [(2024,2027),(2025,2027)]:
        for modo in ['sql','endereco']:
            base=df[df.modalidade==modo].copy()
            treino=base[(base.dia.dt.year==ano)&(base.pago.dt.year<=ano)&(base.hierarquia>0)]
            grupos={k:calibrar(g) for k,g in treino.groupby('grupo')}
            teste=base[base.dia.dt.year.between(ano+1,fim-1)].copy()
            for i in range(4):
                teste[f'q{i}']=teste.grupo.map({k:v['quantis'][i] for k,v in grupos.items() if v})
            r=teste.real/teste.hierarquia
            for p,i in [(50,1),(80,0)]:
                lo,hi=teste[f'q{i}'],teste[f'q{3-i}']
                teste[f'c{p}']=r.between(lo,hi).astype(float).where(lo.notna())
                teste[f'l{p}']=hi-lo
            conjuntos=[('total',teste),('1-4',teste[teste.n.between(1,4)]),
                ('sem_local',teste[teste.sem_geo]),('sem_baixos',teste[teste.real>=1000]),
                ('uma_sem_baixos',teste[(teste.n==1)&(teste.real>=1000)]),
                ('pagamento_no_mes',teste[teste.pago<=teste.corte]),
                *teste.groupby('trimestre'),*teste.groupby('grupo'),
                *teste.groupby(teste.trimestre+' '+teste.grupo)]
            for nome,g in conjuntos:
                if not len(g): continue
                comum=g.dropna(subset=['atual','hierarquia','legado','sem_peso'])
                stats={k:float(g[k].mean()) for k in ['c50','c80','l50','l80']}
                if grupos.get(nome):
                    v=grupos[nome]
                    v.update(c50=stats['c50'],c80=stats['c80'],teste=len(g),predios_teste=g.predio.nunique())
                    v['aprovado']=bool(len(g)>=200 and v['predios_teste']>=30 and
                        abs(stats['c50']-.5)<=.05 and abs(stats['c80']-.8)<=.05)
                if nome in ('total','1-4') and len(comum):
                    print(ano,modo,nome,len(g),len(comum),stats,intervalo(comum.assign(preco=comum.real),200)[:,0])
                for col in ['atual','legado','sem_peso','hierarquia']:
                    linhas.append(dict(calibracao=ano,modo=modo,grupo=nome,metodo=col,alvos=len(g),
                        enderecos=g.predio.nunique(),cobertura=g[col].notna().mean(),
                        **(stats if col=='hierarquia' else {}),
                        **(metricas(comum.real,comum[col]) if len(comum) else {})))
            modelos[f'{ano}/{modo}']={k:v for k,v in grupos.items() if v and v.get('teste')}
    pd.DataFrame(linhas).to_csv(path/'metricas.csv',index=False,float_format='%.6f')
    (path/'grupos.json').write_text(json.dumps(modelos,indent=2,allow_nan=False,default=int))


if __name__=='__main__':
    relatorio(Path(sys.argv[1]))
