import pytest

from grocery.amwine_nutrition import MAX_HTML_CHARS, published_nutrition


def entry(body, title='Состав'):
    return f'''
    <div class="product-narratives__entry">
      <div class="product-narratives__entry-head">
        <h2 class="product-narratives__entry-title">{title}</h2>
      </div>
      <div class="product-narratives__entry-body">
        <div class="crop-spoiler">
          <div class="crop-spoiler__body">
            <div class="crop-spoiler__wysiwyg wysiwyg">{body}</div>
          </div>
          <button>Читать всё</button>
        </div>
      </div>
    </div>
    '''


def page(body):
    return f'<section><div class="product-narratives">{body}</div></section>'


def heading(title, content):
    # The publisher emits nested paragraphs inside its WYSIWYG.
    return f'<p><div class="h4">{title}</div><p>{content}</p></p>'


def values(label):
    return label.basis, label.kcal, label.protein, label.fat, label.carbs


@pytest.mark.parametrize(
    'macros,energy,expected',
    [
        ('Белки — 45 г, жиры — 0,3 г, углеводы — 2 г', '745 кДж / 190 ккал', ('100g',190,45,.3,2)),
        ('Белки — 51 г, жиры — 2,5 г, углеводы — 6 г', '1060 кДж / 250 ккал', ('100g',250,51,2.5,6)),
    ],
)
def test_published_nutrition_from_two_inline_headings(macros, energy, expected):
    html = page(entry(
        heading('Пищевая ценность на 100 г', macros)
        + heading('Энергетическая ценность на 100 г', energy)
        + heading('Сочетания', 'Белки — 999 г')
    ))
    assert values(published_nutrition(html)) == expected


def test_published_nutrition_from_outer_title_with_missing_carbs():
    html = page(entry(
        '<p><ul><li>Белки — 48 г,</li><li>жиры — 7 г</li></ul></p>'
        + heading('Энергетическая ценность на 100 г', '255 ккал'),
        'Пищевая ценность на 100 г',
    ))
    assert values(published_nutrition(html)) == ('100g',255,48,7,None)


def test_published_nutrition_matches_explicit_basis_with_zero_and_repeated_values():
    macros = entry('<p>Белки: <b>0</b> г; жиры — 0&nbsp;г; углеводы — 0 г</p>', 'Пищевая ценность на 100 мл')
    energy = entry('<p>0 ккал</p>', 'Энергетическая ценность на 100 мл')
    assert values(published_nutrition(page(macros + energy + macros))) == ('100ml',0,0,0,0)


def test_published_nutrition_rejects_mixed_bases_and_conflicts():
    macros = entry('<p>Белки — 45 г, жиры — 0,3 г, углеводы — 2 г</p>', 'Пищевая ценность на 100 г')
    energy = entry('<p>190 ккал</p>', 'Энергетическая ценность на 100 мл')
    conflict = entry('<p>Белки — 46 г</p>', 'Пищевая ценность на 100 г')
    assert published_nutrition(page(macros + energy)) is None
    assert published_nutrition(page(macros + conflict)) is None


@pytest.mark.parametrize('placeholder', [
    '—', 'не более 7 г', '7–9 г', '7 г – 9 г', '7 г до 9 г', '-7 г', '7 г/100 мл', '7 г на 100 мл',
])
def test_published_nutrition_leaves_unsupported_macros_unknown(placeholder):
    html = page(entry(
        f'<p>Белки — {placeholder}; жиры — 6 г; углеводы — 2 г</p>'
        + heading('Энергетическая ценность на 100 г', '745 кДж'),
        'Пищевая ценность на 100 г',
    ))
    assert values(published_nutrition(html)) == ('100g',None,None,6,2)


def test_published_nutrition_does_not_read_nonlabel_content():
    hidden = (
        '<template><div class="h4">Пищевая ценность на 100 г</div><p>Белки — 2 г</p></template>'
        '<div hidden><div class="h4">Пищевая ценность на 100 г</div><p>Белки — 3 г</p></div>'
    )
    outside = '<a>Пищевая ценность на 100 г</a><p>Белки — 45 г, жиры — 3 г, углеводы — 2 г</p>'
    no_basis = page(entry('<p>Белки — 45 г</p>', 'Пищевая ценность'))
    assert published_nutrition(outside + no_basis + page(entry(hidden))) is None
    assert published_nutrition('x' * MAX_HTML_CHARS + page(entry(hidden))) is None
