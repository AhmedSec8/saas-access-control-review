<div dir="rtl">

# مراجعة تطبيق كتبه شخص آخر

[English](README.md)

[VAmPI](https://github.com/erev0s/VAmPI) خدمة تدريبية عامة فيها أخطاء معروفة. كتبها صاحبها لاختبار أدوات الأمان، ويمكن تشغيلها بأخطائها أو بعد إصلاح معظمها. لذلك تصلح لمعرفة أمرين: هل تجد هذه المراجعة الخطأ الموجود؟ وهل تسكت حيث لا يوجد خطأ؟

يحدد ملف [<code dir="ltr">policy.yaml</code>](policy.yaml) من يحق له أن يفعل ماذا. كُتب من وصف VAmPI نفسه، لا مما وجدته المراجعة.

## النتائج

الإصدار [<code dir="ltr">9d79f9d</code>](https://github.com/erev0s/VAmPI/tree/9d79f9d) من VAmPI، و42 فحصًا في نحو ثانية واحدة. كُررت المراجعة 12 مرة في كل وضع، وكانت النتيجة نفسها كل مرة.

| | مذكور في قائمة VAmPI | مع الأخطاء | بعد الإصلاح |
|---|---|---|---|
| يستطيع أي مستخدم تغيير كلمة مرور غيره | نعم | **وُجد** | كلمة مرور غيره لا تتغير، انظر أدناه |
| يستطيع أي مستخدم قراءة النص السري في كتاب غيره | نعم | **وُجد** | نجح الفحص |
| من يسجّل حسابًا جديدًا يصبح مديرًا بإضافة حقل واحد | نعم | **وُجد** | نجح الفحص |
| عنوان واحد يعرض كل المستخدمين وكلمات مرورهم، حتى دون تسجيل دخول | نعم | **وُجد** | **وُجد**، وفي الكود تعليق يقول إنه باقٍ |
| طلب تغيير بريد شخص آخر يُجاب عنه بالنجاح، ويتغير بريد صاحب الطلب | لا | **وُجد** | **وُجد** |

بعد الإصلاح يصبح طلب تغيير كلمة مرور شخص آخر مثل السطر الأخير: يقول التطبيق إن العملية نجحت، ويغيّر كلمة مرور صاحب الطلب نفسه. لا يصل أحد بهذا إلى حساب غيره، لكن الرد خاطئ، وصاحب الطلب لم يعد يعرف كلمة مروره. ظهر ذلك لأن السياسة تتوقع الرفض، ولأن قاعدة البيانات تبيّن أي حساب تغيّر. أما الرد 204 وحده فكان سيبدو نجاحًا.

ما لا تبحث عنه المراجعة: حقن SQL، وضعف مفتاح التوقيع، وبطء فحص عناوين البريد، وغياب حد للمحاولات، والرسائل التي تكشف أسماء المستخدمين. هذه أيضًا في قائمة VAmPI، لكنها لا تخص الصلاحيات.

تقرير من هذا التشغيل: [<code dir="ltr">docs/vampi-report.html</code>](../../docs/vampi-report.html). نزّله وافتحه في المتصفح.

## جرّبه بنفسك

أخطاء VAmPI مقصودة، والأوامر التالية تبقيه على حاسوبك وحده. مع [uv](https://docs.astral.sh/uv/) في نافذة أولى:

</div>

```sh
git clone https://github.com/erev0s/VAmPI.git
cd VAmPI
export vulnerable=1 tokentimetolive=3600
uv run --no-project --managed-python --python 3.11 --with-requirements requirements.txt python -c "from config import vuln_app; vuln_app.run(host='127.0.0.1', port=5002)"
```

<div dir="rtl">

وفي نافذة ثانية، من مجلد هذا المشروع:

</div>

```sh
curl http://127.0.0.1:5002/createdb
export VAMPI_DATABASE=/path/to/VAmPI/database/database.db
access-review run --policy examples/vampi/policy.yaml --output vampi-report
```

<div dir="rtl">

في PowerShell اكتب <code dir="ltr">$env:vulnerable=1; $env:tokentimetolive=3600</code> و<code dir="ltr">$env:VAMPI_DATABASE="C:\...\database.db"</code> بدل السطور التي تبدأ بكلمة <code dir="ltr">export</code>. ولتجربة الوضع المُصلح أوقف VAmPI وشغّله من جديد مع <code dir="ltr">vulnerable=0</code>.

</div>
